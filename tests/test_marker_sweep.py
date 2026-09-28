"""test_marker_sweep.py — BT-4: agent-to-agent markers never reach the chat.

acme, 2026-09-28 — Muse ended a delegated turn with the report object bare on
one line and then `⟦report⟧ {..}⟦anchor⟧ {"info":true} prose` on the next.
The old pattern read each payload up to the LAST `}` on its line, so neither
marker parsed and the operator saw both JSON objects in the chat.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coordwake import WakeMixin as CoordWakeMixin  # noqa: E402
from runner import ChatRunner  # noqa: E402

ACME = (
    "#VW2 done — director en commit 52a9521.\n"
    '{"for":["rq-7d930b"],"status":"done","commit":"52a9521"}\n'
    "\n"
    '⟦report⟧ {"for":["rq-7d930b"],"status":"done","commit":"52a9521"}'
    '⟦anchor⟧ {"info":true} Sesión residual terminada. Nada pendiente'
)


def _runner() -> ChatRunner:
    r = ChatRunner.__new__(ChatRunner)
    r.conv = "_onboarding_v1"
    r.daemon = None
    r.report = None
    r.become = None
    return r


def test_markers_on_one_line_are_parsed_and_the_echo_is_dropped() -> None:
    r = _runner()
    out = r._strip_all_anchor_markers(ACME)
    assert r.report == {"for": ["rq-7d930b"], "status": "done", "commit": "52a9521"}
    assert "⟦" not in out and "{" not in out
    assert out.startswith("#VW2 done")
    assert "Sesión residual terminada. Nada pendiente" in out


def test_a_marker_word_in_prose_is_left_alone() -> None:
    r = _runner()
    text = "I will send the [report] tomorrow."
    assert r._strip_all_anchor_markers(text) == text
    assert r.report is None


def test_a_broken_payload_is_removed_to_the_end_of_its_line() -> None:
    r = _runner()
    out = r._strip_all_anchor_markers('done\n⟦report⟧ {"outcome": nope}\nbye')
    assert out == "done\nbye" and r.report is None


def test_status_done_reads_as_success() -> None:
    assert CoordWakeMixin._report_outcome({"status": "done"}) == "success"
    assert CoordWakeMixin._report_outcome({"outcome": "blocked"}) == "blocked"
    assert CoordWakeMixin._report_outcome(None) == ""
