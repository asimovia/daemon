"""test_engine_switch.py — ES-1: switching a conv's code client from the header.

Operator (2026-09-27): *"quiero poder cambiar ahí entre muse, claude code,
codex… y la siguiente vez que lance un prompt ya se ejecuta con el nuevo…
tiene que marcarse un separador en el chat… e inicializar el contexto en la
primera petición al nuevo agente"*.

Pinned here, without spawning a daemon:
  1. a header pin beats the member card on every turn, until the card is saved;
  2. a change of engine leaves a persisted `chat.notice` divider in the thread;
  3. only a change of CLIENT asks for the full briefing; a model change does not;
  4. the briefing of that first turn is a first-turn briefing plus a warning.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatspawn import ChatSpawnMixin, _engine_label  # noqa: E402
from convmeta import ConvMetaMixin  # noqa: E402
from paths import Paths  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402
from teamsvc import TeamMixin  # noqa: E402


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Card:
    def __init__(self, fm: Dict[str, Any]) -> None:
        self.fm = fm

    def team_get(self, _member: str) -> Dict[str, Any]:
        return {"frontmatter": self.fm, "body": "You are A01."}

    def exists(self, mid: str) -> bool:
        return mid == "a01"


class _Svc(ConvMetaMixin, ChatSpawnMixin, TeamMixin):
    def __init__(self, root: Path, card: Dict[str, Any]) -> None:
        self.paths = Paths(root)
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.hub = _Hub()
        self.team_store = _Card(card)

    # the freeze / singleton checks are not what this file is about
    def _conv_meta_get_member(self, conv: str):  # type: ignore[override]
        return "a01"

    def _conv_has_message(self, conv: str) -> bool:  # type: ignore[override]
        return True


def _svc(tmp_path: Path) -> _Svc:
    return _Svc(tmp_path, {"client": "claude-code", "model": "opus", "kind": "role"})


def _prep(svc: _Svc, **body: Any):
    err, _t, client, _m, _e, provider = svc._member_dispatch_prep(
        "c1",
        "a01",
        body_agent_type=None,
        body_model=body.get("model"),
        body_effort=None,
        body_client=body.get("client"),
        body_provider=body.get("provider"),
    )
    assert err is None
    return client, provider


def test_engine_label_names_the_backend_only_when_it_matters() -> None:
    assert _engine_label(None, None) == "claude-code"
    assert _engine_label("claude-code", "anthropic") == "claude-code"
    assert _engine_label("claude-code", "zai") == "claude-code · zai"
    assert _engine_label("codex", "anthropic") == "codex"


def test_header_pin_beats_the_card_until_the_card_is_saved(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    assert _prep(svc) == ("claude-code", "anthropic")

    svc._conv_meta_bookkeeping(
        "c1", engine_pin={"client": "codex", "provider": "anthropic"}
    )
    # A wake / queued turn carries no engine of its own: the pin still holds.
    assert _prep(svc) == ("codex", "anthropic")
    # An explicit body still wins over everything.
    assert _prep(svc, client="muse")[0] == "muse"

    # Saving the member card is choosing the card's engine again.
    svc._conv_meta_set("c1", "custom", None, member="a01", client="codex")
    svc._team_sync_bound_convs("a01", svc.team_store.fm)
    assert svc._conv_meta_get_engine_pin("c1") is None
    # …and every open tab hears it, pin stored or not.
    assert {"type": "conv.engine_unpinned", "conv": "c1"} in svc.hub.events
    assert _prep(svc) == ("claude-code", "anthropic")


def test_a_client_change_marks_the_thread_and_asks_for_a_full_briefing(
    tmp_path: Path,
) -> None:
    svc = _svc(tmp_path)
    # First turn ever: nothing to compare with, no divider.
    assert svc._note_engine_change("c1", "claude-code", "anthropic", "opus") is None
    assert svc.hub.events == []
    # Same engine again: silence.
    assert svc._note_engine_change("c1", "claude-code", "anthropic", "opus") is None
    assert svc.hub.events == []

    # New client → divider + the previous client's name for the briefing.
    assert svc._note_engine_change("c1", "codex", None, "") == "claude-code"
    ev = svc.hub.events[-1]
    assert ev["type"] == "chat.notice" and ev["reason"] == "engine"
    assert "codex" in ev["text"] and "was claude-code · opus" in ev["text"]

    # Persisted: it comes back with the history, not only over the socket.
    lines = [
        json.loads(line)
        for f in sorted(svc.paths.timeline_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    assert any(e.get("type") == "chat.notice" and e.get("conv") == "c1" for e in lines)

    # A model change on the same client: divider, but no re-briefing.
    assert svc._note_engine_change("c1", "codex", None, "gpt-5") is None
    assert svc.hub.events[-1]["text"].startswith("Model from here: gpt-5")


def test_first_turn_on_a_new_client_gets_the_full_briefing(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    paths.timeline_dir.mkdir(parents=True, exist_ok=True)
    # A conv with history: normally a "role reminder" turn.
    (paths.timeline_dir / "2026-09-27.jsonl").write_text(
        json.dumps({"type": "chat.assistant.final", "conv": "c1", "text": "hi"}) + "\n"
    )

    def brief(**kw: Any) -> BriefingPipeline:
        return BriefingPipeline(
            paths=paths,
            cluster=None,
            identity="me",
            conv="c1",
            user_text="go",
            member_body="You are A01.",
            **kw,
        )

    plain = brief()
    assert plain.is_first_turn is False
    assert plain._section_engine_switch() == ""
    assert plain._section_member() == ""

    switched = brief(engine_switched="claude-code")
    assert switched.is_first_turn is True
    assert "`claude-code`" in switched._section_engine_switch()
    assert "You are A01." in switched._section_member()


def test_a_stale_member_id_from_an_old_tab_heals_to_the_conv_binding(
    tmp_path: Path,
) -> None:
    """demo-clone 2026-09-27: a tab cached `architect-master` (renamed to `a01`
    by GA-9) and every turn 400'd "unknown team member"."""
    svc = _svc(tmp_path)
    assert svc._heal_dispatch_member("c1", "architect-master") == "a01"
    assert svc._heal_dispatch_member("c1", "a01") == "a01"


def test_a_wake_on_a_pinned_conv_keeps_the_pinned_model_not_the_cards(
    tmp_path: Path,
) -> None:
    """RUN-1 — Muse pinned in the header, wake arrives with no engine: it must
    run Muse's model, not Muse + the card's `opus`."""
    svc = _svc(tmp_path)
    svc._conv_meta_set(
        "c1", "custom", None, member="a01", client="muse", model="muse-spark-1.3"
    )
    svc._conv_meta_bookkeeping(
        "c1", engine_pin={"client": "muse", "provider": "anthropic"}
    )
    err, _t, client, model, _e, _p = svc._member_dispatch_prep(
        "c1", "a01", body_agent_type=None, body_model=None, body_effort=None
    )
    assert err is None and (client, model) == ("muse", "muse-spark-1.3")


def test_under_a_foreign_pin_no_model_means_the_cli_default(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc._conv_meta_bookkeeping(
        "c1", engine_pin={"client": "codex", "provider": "anthropic"}
    )
    _err, _t, client, model, _e, _p = svc._member_dispatch_prep(
        "c1", "a01", body_agent_type=None, body_model=None, body_effort=None
    )
    assert (client, model) == ("codex", "")


# ── ENG1 (acme, 2026-10-19) — the header switch applies at once ─────────────
# The header's engine reached the daemon only with the operator's next
# message; every turn the daemon started itself (wakes, queue, children)
# kept the old Muse pin, and a day of acme work was billed to Muse.


def test_header_switch_applies_without_a_message(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc._conv_meta_bookkeeping(
        "c1", engine_pin={"client": "muse", "provider": "anthropic"}
    )
    assert _prep(svc) == ("muse", "anthropic")  # a wake, before the fix
    code, body = svc.chat_engine_pin_http(
        "c1", {"client": "claude-code", "model": "opus"}
    )
    assert code == 200 and body["engine_pin"]["client"] == "claude-code"
    client, _p = _prep(svc)  # the next wake, no operator message in between
    assert client == "claude-code"
    assert any(
        e.get("type") == "conv.meta_updated" and e.get("engine_pin")
        for e in svc.hub.events
    )


def test_clearing_the_pin_gives_the_turn_back_to_the_card(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc._conv_meta_bookkeeping(
        "c1", engine_pin={"client": "muse", "provider": "anthropic"}
    )
    assert svc.chat_engine_pin_http("c1", {"clear": True})[0] == 200
    assert svc._conv_meta_get_engine_pin("c1") is None
    assert _prep(svc)[0] == "claude-code"


def test_a_pin_without_a_client_is_refused(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    assert svc.chat_engine_pin_http("c1", {})[0] == 400
    assert svc.chat_engine_pin_http("c1", {"client": "a b; rm"})[0] == 400
    assert svc._conv_meta_get_engine_pin("c1") is None
