"""ATT1 — images reach the agent, and a queued message keeps its images."""

from __future__ import annotations

import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chatqueue import ChatQueueManager, queue_route_post  # noqa: E402
from paths import Paths  # noqa: E402
from uploads import UploadStore, prompt_with_attachments  # noqa: E402

PNG = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
    )
).decode()


class _Hub:
    def __init__(self) -> None:
        self.events: list = []

    def broadcast(self, ev):
        self.events.append(ev)
        return ev


def _store(tmp_path: Path):
    (tmp_path / ".meshkore" / "public").mkdir(parents=True)
    paths = Paths(tmp_path)
    return paths, UploadStore(paths, None)


def test_the_agent_prompt_names_every_image_path(tmp_path: Path) -> None:
    _, store = _store(tmp_path)
    att = store.save_dispatch(
        conv="c1",
        images=[{"media_type": "image/png", "data": PNG}],
        ts_iso="2026-09-29T00:00:00Z",
    )
    paths = store.local_paths(att)
    assert len(paths) == 1 and Path(paths[0]).is_file()
    out = prompt_with_attachments("revisa esto", paths)
    assert out.startswith("revisa esto") and paths[0] in out and "1 image " in out
    assert prompt_with_attachments("solo texto", []) == "solo texto"


def test_a_queued_message_keeps_its_images(tmp_path: Path) -> None:
    paths, store = _store(tmp_path)
    mgr = ChatQueueManager(paths, _Hub())
    code, body = queue_route_post(
        mgr,
        "c1/queue",
        {"text": "programado", "images": [{"media_type": "image/png", "data": PNG}]},
        upload_store=store,
    )
    assert code == 200
    att = body["item"]["attachments"]
    assert len(att) == 1 and att[0]["url"].startswith("/chat/uploads/")
    head = mgr.pop_head("c1")
    assert head["text"] == "programado" and head["attachments"] == att
    assert store.local_paths(head["attachments"])


def test_an_image_only_queued_message_is_accepted(tmp_path: Path) -> None:
    paths, store = _store(tmp_path)
    mgr = ChatQueueManager(paths, _Hub())
    code, body = queue_route_post(
        mgr,
        "c1/queue",
        {"images": [{"media_type": "image/png", "data": PNG}]},
        upload_store=store,
    )
    assert code == 200 and body["item"]["text"] == "(see attached image)"
