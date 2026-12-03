"""Meta Muse Code driver (DM-CLI-11).

Verified against Muse Code 1.1.1 on 2026-09-12: exec --json emits
run.output.delta and run.terminal.* envelopes, not MSP notifications.
Models come from the installed CLI's MSP model/list catalog. The default
currently resolves to muse-spark-1.3-contributor; contributor labels retain
Meta's content-use distinction. Credentials belong to Muse, never MeshKore.
The runner supplies a regular temporary file as stdin: --prompt-file
/dev/stdin accepts it, avoids argv size limits and leaves no named prompt
file. A pipe is rejected by Muse. Cross-turn history remains daemon-owned.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .base import ClientDriver, Final, TextDelta, ToolResult, ToolUse


def _tool_detail(text: Any) -> Optional[Dict[str, Any]]:
    """OBS-1 — Muse never reports a tool's arguments up front, only in its
    result: `{"command", "exit_code", "terminal_status", "output", ...}` as
    JSON text. Keep the part a person debugging a stuck turn needs — which
    command, how it ended, the last lines — and nothing bulky. acme,
    2026-09-28: 35 minutes of 300-second `bash` calls with no way to see
    which command kept timing out."""
    if not isinstance(text, str) or not text.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    out: Dict[str, Any] = {}
    for key in ("command", "path", "file_path", "pattern", "url"):
        v = data.get(key)
        if isinstance(v, str) and v:
            out[key] = v[:500]
    if "exit_code" in data:
        out["exit_code"] = data.get("exit_code")
    status = data.get("terminal_status") or data.get("status")
    if isinstance(status, str):
        out["status"] = status
    output = data.get("output")
    if isinstance(output, str) and output.strip():
        out["output_tail"] = output[-400:]
    return out or None


class MuseDriver(ClientDriver):
    prompt_file_stdin = True
    id = "muse"
    label = "Muse Code (Meta)"

    def find_binary(self) -> Optional[str]:
        # DM-CLI-15 — the old probe was posix-shaped (PATH + ~/.local/bin)
        # and missed a Windows install: the binary lives under
        # %APPDATA%/npm/muse.cmd, %LOCALAPPDATA%/Programs/... or a scoop
        # shim, and a service-run daemon often has a minimal PATH, so
        # which("muse") alone misses those too. Probe the .cmd/.exe names
        # plus the known per-user locations; every candidate is verified
        # present before it is returned.
        for name in ("muse", "muse.cmd", "muse.exe"):
            found = shutil.which(name)
            if found:
                return found
        candidates = [os.path.expanduser("~/.local/bin/muse")]
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(os.path.join(appdata, "npm", "muse.cmd"))
            candidates.append(os.path.join(appdata, "npm", "muse"))
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if localappdata:
            candidates.append(
                os.path.join(localappdata, "Programs", "muse", "muse.exe")
            )
        userprofile = os.environ.get("USERPROFILE", "").strip()
        if userprofile:
            candidates.append(os.path.join(userprofile, "scoop", "shims", "muse.exe"))
        for candidate in candidates:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    def install_hint(self) -> str:
        return "curl -fsSL https://dev.meta.ai/install.sh | bash; then muse login"

    def auth_configured(self) -> Optional[bool]:
        if os.environ.get("META_API_KEY", "").strip():
            return True
        # DM-CLI-15 — on Windows the CLI stores its auth record under
        # %APPDATA%/muse/auth.json, not ~/.config. MUSE_AUTH_PATH still
        # wins when set (tests + exotic layouts).
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            win_default = Path(appdata) / "muse/auth.json"
        else:
            config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
            win_default = config / "muse/auth.json"
        path = Path(os.environ.get("MUSE_AUTH_PATH") or win_default)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            meta = record.get("providers", {}).get("meta", {})
            if not isinstance(meta, dict):
                return False
            # Muse's successful macOS device login stores tokens in Keychain;
            # auth.json contains only this marker. Never read/export tokens
            # from Keychain. As with other drivers, this is a local setup
            # probe, not a network guarantee that the credential is unexpired.
            if (
                meta.get("mechanism") in ("oauth", "api_key")
                and meta.get("storage") == "keychain"
            ):
                return True
            if meta.get("mechanism") == "oauth":
                return meta.get("storage") == "keychain" or bool(
                    meta.get("access_token")
                )
            return bool(meta.get("api_key"))
        except (OSError, ValueError, AttributeError, TypeError):
            return False

    def models_catalog(self) -> List[Dict[str, Any]]:
        return [
            {"id": "", "label": "Default (Muse CLI config)"},
            {"id": "muse-spark-1.3", "label": "Muse Spark 1.3"},
            {
                "id": "muse-spark-1.3-contributor",
                "label": "Muse Spark 1.3 Contributor (content may improve Meta products)",
            },
            {"id": "muse-spark-1.2", "label": "Muse Spark 1.2"},
            {
                "id": "muse-spark-1.2-contributor",
                "label": "Muse Spark 1.2 Contributor (content may improve Meta products)",
            },
        ]

    def efforts_catalog(self) -> List[Dict[str, Any]]:
        return [{"id": "default", "label": "Default (high)"}] + [
            {"id": level, "label": level.title()}
            for level in (
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
                "ultra",
            )
        ]

    def build_args(
        self,
        binary: str,
        *,
        prompt: str,
        model: Optional[str],
        effort: Optional[str],
        session_id: str,
        use_session: bool,
    ) -> List[str]:
        args = [binary, "exec", "--json", "--yolo", "--no-foreign-personal-context"]
        # ATM18 — an Anthropic/ZAI id saved under muse (pre-ATM17 member
        # file) is dropped, not forwarded; the driver's own muse-spark
        # ids are untouched (see coerce_foreign_model's carve-out).
        if self.coerce_foreign_model(model):
            args.extend(["--model", model])
        if effort and effort != "default":
            args.extend(["--reasoning-effort", effort])
        args.extend(["--prompt-file", "/dev/stdin"])
        return args

    def write_prompt(self, proc: Any, prompt: str) -> None:
        if proc.stdin is not None:
            proc.stdin.close()

    def parse_stream_line(self, line: str) -> List[Any]:
        try:
            envelope = json.loads(line)
        except ValueError:
            return []
        if not isinstance(envelope, dict):
            return []
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            return []
        kind = envelope.get("payload_type")
        if kind == "task.lifecycle.side_effect_intent":
            event = payload.get("event")
            if isinstance(event, dict):
                operation = event.get("operation")
                if isinstance(operation, str) and operation.startswith("tool:"):
                    # exec reports the tool name but not its arguments here.
                    return [ToolUse(name=operation[5:], input={})]
        if kind == "task.lifecycle.status":
            # Muse does NOT stream token deltas: it emits ONE run.output.delta
            # carrying the whole answer, at the end. Measured 2026-09-13 — a
            # trivial "reply with OK" turn produced exactly one. Real turns in
            # this cluster run 1-30 minutes (median ~5), so between the first
            # tool call and the answer the cockpit had literally nothing to
            # draw and every long turn looked hung. It was not: the operator
            # was watching a working agent with no pulse.
            #
            # These status events are that pulse, and we were dropping them.
            # The useful one says "opening meta model stream attempt 3/10" —
            # i.e. the model call is being RETRIED, which is precisely what a
            # multi-minute silence is made of. Surfaced as ToolUse because
            # that is the only primitive the cockpit already renders as a
            # progress line; `stream_succeeded` is deliberately skipped (it
            # would double every line for no added information).
            event = payload.get("event")
            if not isinstance(event, dict):
                return []
            details = event.get("details")
            details = details if isinstance(details, dict) else {}
            if details.get("phase") != "opening_stream":
                return []
            attempt = max_attempts = None
            for facet in details.get("facets") or []:
                if isinstance(facet, dict) and facet.get("kind") == "external_attempt":
                    attempt = facet.get("attempt")
                    max_attempts = facet.get("max_attempts")
                    break
            # Attempt 1 is the ordinary start of a step — name it plainly. A
            # retry is the interesting case, so it carries its own count.
            if isinstance(attempt, int) and attempt > 1:
                label = f"muse · retrying model stream ({attempt}/{max_attempts})"
            else:
                label = "muse · thinking"
            return [ToolUse(name=label, input={})]
        if kind == "tool.result":
            facts = payload.get("correlation_facts")
            if isinstance(facts, dict):
                return [
                    ToolResult(
                        ok=facts.get("outcome") == "success",
                        detail=_tool_detail(payload.get("text")),
                    )
                ]
        if kind == "run.output.delta":
            text = payload.get("text")
            return [TextDelta(text)] if isinstance(text, str) and text else []
        if kind in (
            "run.terminal.completed",
            "run.terminal.failed",
            "run.terminal.cancelled",
        ):
            text = payload.get("text")
            if kind != "run.terminal.completed":
                reason = payload.get("reason") or text or "Turn did not complete"
                return [Final(text=f"[muse error] {reason}")]
            return [Final(text=text if isinstance(text, str) else "")]
        return []
