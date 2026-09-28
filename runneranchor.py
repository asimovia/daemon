"""runneranchor.py — extracted from runner.py (daemon-architecture-v2 Phase 3d).

RunnerAnchorMixin: methods moved VERBATIM out of ChatRunner; Daemon inherits both so
every self.* resolves on the combined instance -> byte-identical."""

from __future__ import annotations

import json
import re
from typing import List

from utils import _log


#: BT-4 — the opening of any marker in the family, bracket-agnostic like
#: the runner's `_ANCHOR_RE`. The payload is NOT part of the pattern: it is
#: read with `raw_decode` from where the marker ends, so it stops at the
#: JSON's own closing brace. The old `\{[^\n]*\}` ran greedily to the
#: LAST brace on the line, so `⟦report⟧ {..}⟦anchor⟧ {..} prose` (acme,
#: 2026-09-28, one line from Muse) was unparseable JSON, matched nothing
#: and reached the operator verbatim.
_MARKER_OPEN = r"(?:⟦|〚|【|\[\[?)"
_MARKER_CLOSE = r"(?:⟧|〛|】|\]\]?)"
_DECODER = json.JSONDecoder()


def sweep_markers(text: str, name: str, on_payload=None, *, count: int = 0) -> str:
    """Remove every `⟦<name>⟧ {json}` in `text` (at most `count` when > 0),
    wherever it sits on its line, calling `on_payload(obj_or_None, raw)` for
    each. A payload that does not decode is removed to the end of its line:
    a broken marker must not leak into the chat either."""
    if name not in text:
        return text
    rx = re.compile(_MARKER_OPEN + re.escape(name) + _MARKER_CLOSE + r"[ \t]*")
    out: List[str] = []
    pos = 0
    n = 0
    while True:
        m = rx.search(text, pos)
        if not m or (count and n >= count):
            break
        start, end = m.start(), m.end()
        if end < len(text) and text[end] == "{":
            try:
                obj, stop = _DECODER.raw_decode(text, end)
                raw = text[end:stop]
            except ValueError:
                nl = text.find("\n", end)
                stop = len(text) if nl < 0 else nl
                obj, raw = None, text[end:stop]
        else:
            # A bare mention of the marker name in prose, not a marker.
            out.append(text[pos:end])
            pos = end
            continue
        if on_payload is not None:
            on_payload(obj, raw)
        out.append(text[pos:start])
        # Eat the spaces after the payload, and its newline when the marker
        # was the whole rest of the line.
        while stop < len(text) and text[stop] in " \t":
            stop += 1
        if (
            stop < len(text)
            and text[stop] == "\n"
            and (not out[-1] or out[-1].endswith("\n"))
        ):
            stop += 1
        pos = stop
        n += 1
    out.append(text[pos:])
    return "".join(out)


def drop_echoed_payload(text: str, payload) -> str:
    """BT-4 — remove lines that are nothing but `payload` as JSON. Some CLIs
    (Muse) print the report object once bare and once behind its marker."""
    if not isinstance(payload, dict) or "{" not in text:
        return text
    kept = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                if json.loads(s) == payload:
                    continue
            except ValueError:
                pass
        kept.append(ln)
    return "\n".join(kept)


class RunnerAnchorMixin:
    def _resolve_anchor_head(self, more_text: str, *, force: bool = False) -> str:
        """Buffer the head of the reply until we can decide whether
        it opens with an anchor marker. Returns the text that's safe
        to forward downstream (i.e. the head minus any marker line).

        Called for every delta until `_anchor_head_resolved` is True.
        `force=True` resolves unconditionally — for the end-of-stream
        flush (DM-CLI-10), when no more fragments can arrive so waiting
        for a first line is pointless."""
        self._head_buffer += more_text
        # Wait for at least one full line OR a hard 4 KB cap before
        # deciding — protects against fragmented first deltas.
        if (
            not force
            and "\n" not in self._head_buffer
            and len(self._head_buffer) < 4096
        ):
            return ""  # hold the entire buffer for now
        head = self._head_buffer.lstrip()
        # Strip leading whitespace; re-anchor the offset.
        lstripped_len = len(self._head_buffer) - len(head)
        # BT-4 — decode the payload from where the marker ends instead of
        # to the last `}` on the line, so a second marker (or prose) on the
        # same line does not turn a valid anchor into "malformed JSON".
        m = re.match(_MARKER_OPEN + r"anchor" + _MARKER_CLOSE + r"[ \t]*", head)
        consumed = 0
        raw_payload = ""
        err = None
        if m and head[m.end() : m.end() + 1] == "{":
            try:
                _obj, stop = _DECODER.raw_decode(head, m.end())
                raw_payload = head[m.end() : stop]
            except ValueError as e:
                nl = head.find("\n", m.end())
                stop = len(head) if nl < 0 else nl
                raw_payload, err = head[m.end() : stop], e
            while stop < len(head) and head[stop] in " \t":
                stop += 1
            if stop < len(head) and head[stop] == "\n":
                stop += 1
            consumed = stop
        else:
            m = None
        if m:
            try:
                if err is not None:
                    raise json.JSONDecodeError(str(err), raw_payload, 0)
                payload = json.loads(raw_payload)
            except json.JSONDecodeError as e:
                if self.daemon is not None:
                    try:
                        self.daemon._handle_anchor_rejected(
                            self.conv, f"malformed JSON: {e}", raw=raw_payload
                        )
                    except Exception:
                        pass
                else:
                    _log(f"anchor: malformed JSON in conv {self.conv}: {e}")
                payload = None
            if payload is not None and self.daemon is not None:
                try:
                    self.daemon._handle_anchor(self.conv, payload, raw=raw_payload)
                except Exception as e:
                    _log(f"anchor: handler raised for conv {self.conv}: {e}")
            elif payload is not None:
                # No daemon ref (standalone) — log and continue.
                _log(f"anchor (no daemon ref): conv={self.conv} payload={payload!r}")
            # Consume up to + including the matched marker line.
            consumed_end = lstripped_len + consumed
            visible = self._head_buffer[consumed_end:]
        else:
            # No marker → operator-visible from the start. Notify the
            # daemon so it can broadcast `conv.anchor_missing` once.
            if self.daemon is not None:
                try:
                    self.daemon._handle_anchor_missing(self.conv)
                except Exception:
                    pass
            visible = self._head_buffer
        self._head_buffer = ""
        self._anchor_head_resolved = True
        return self._strip_anchor_progress(visible)

    def _strip_anchor_progress(self, text: str) -> str:
        """HD-2: also captures + strips a streamed `⟦report⟧` marker.

        Detect `⟦anchor-progress⟧ {...}` lines anywhere in `text`,
        notify the daemon, and remove them so they don't reach the
        chat thread."""
        # py-1.14.10 — bracket-agnostic fast-path guard (see _ANCHOR_RE).
        text = self._take_report(text)
        text = self._take_become(text)

        def _progress(payload, raw: str) -> None:
            if payload is not None and self.daemon is not None:
                try:
                    self.daemon._handle_anchor_progress(self.conv, payload, raw=raw)
                except Exception as e:
                    _log(f"anchor-progress: handler raised: {e}")

        return sweep_markers(text, "anchor-progress", _progress)

    def _take_report(self, text: str) -> str:
        """HD-2 — pull a `⟦report⟧ {...}` marker out of `text`: parse the JSON
        into `self.report` (last one wins) and return the text without it.
        Malformed JSON is logged and stripped anyway — a broken marker must
        not leak into the chat, and "no report" is the honest outcome."""
        if "report" not in text:
            return text

        def _grab(payload, raw: str) -> None:
            if isinstance(payload, dict):
                self.report = payload
            elif payload is None:
                _log(f"report: malformed JSON in conv {self.conv}: {raw[:120]}")
            else:
                _log(f"report: not an object in conv {self.conv}: {raw[:120]}")

        text = sweep_markers(text, "report", _grab)
        return drop_echoed_payload(text, getattr(self, "report", None))

    def _take_become(self, text: str) -> str:
        """GA-3 — pull `⟦become⟧ <member id>` out of `text`.

        Recorded on the runner and applied when the turn finalises; the
        marker itself never reaches the chat bubble, like every other
        marker in this family. Last one wins: an agent that changes its
        mind twice in one turn ends up as the profile it named last."""
        if "become" not in text:
            return text

        def _grab(m: "re.Match[str]") -> str:
            self.become = m.group(1).strip()
            return ""

        return self._BECOME_RE.sub(_grab, text)

    def _strip_all_anchor_markers(self, text: str) -> str:
        """py-1.13.2 (anchor-strip-final fix, 2026-06-12). Belt-and-
        suspenders strip for the FINAL assistant message. The Claude SDK
        emits a `result` event with the entire reply in one piece; when
        present, daemon prefers `result_text` over `_cumulative_text`
        (the latter was already stripped delta-by-delta in
        `_resolve_anchor_head` + `_strip_anchor_progress`). That bypass
        meant `⟦anchor⟧ {...}` and `⟦anchor-progress⟧ {...}` lines
        leaked into the persisted timeline AND the broadcast chat
        message — operator saw the wire-protocol marker in chat.

        This helper sweeps both marker shapes from the final text. Pure
        text scrubbing — the side-effects (anchor handler, init/task
        file creation, conv_meta persist) already ran during the
        streaming pass. We only need to redact for display."""
        # py-1.14.10 — bracket-agnostic fast-path guard (see _ANCHOR_RE).
        # "anchor" in prose is harmless: the regexes still require a
        # bracket-wrapped marker + JSON body, so a bare word never matches.
        # HD-2 — the report marker rides the same sweep (and the delta path
        # below), so the final text is clean whichever path produced it.
        text = self._take_report(text)
        text = self._take_become(text)
        if "anchor" not in text:
            return text
        cleaned = sweep_markers(text, "anchor", count=1)
        cleaned = sweep_markers(cleaned, "anchor-progress")
        return cleaned.lstrip("\n")
