"""folderpick.py — open the OS's native "choose folder" dialog (PICK1).

A browser cannot hand the cockpit a folder's absolute path, but the daemon
runs on the operator's machine, so it can open the real dialog and return
the path. One dialog at a time; a headless host (no display) answers 501 and
the cockpit keeps the paste field.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

# The operator may leave the dialog open a while; past this it is abandoned.
_PICK_TIMEOUT_S = 600
_pick_lock = threading.Lock()


def _osa_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _pick_command(prompt: str, start: Optional[str]) -> Optional[List[str]]:
    """The dialog command for this OS, or None when none can be shown."""
    if sys.platform == "darwin":
        loc = f" default location (POSIX file {_osa_quote(start)})" if start else ""
        return [
            "osascript",
            "-e",
            "activate",
            "-e",
            f"POSIX path of (choose folder with prompt {_osa_quote(prompt)}{loc})",
        ]
    if sys.platform.startswith("win"):
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
            f"$d.Description='{prompt.replace(chr(39), chr(39) * 2)}';"
            + (
                f"$d.SelectedPath='{start.replace(chr(39), chr(39) * 2)}';"
                if start
                else ""
            )
            + "if($d.ShowDialog() -eq 'OK'){Write-Output $d.SelectedPath}"
        )
        return ["powershell", "-NoProfile", "-STA", "-Command", script]
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    if shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--directory", f"--title={prompt}"]
        if start:
            cmd.append(f"--filename={start.rstrip('/')}/")
        return cmd
    if shutil.which("kdialog"):
        return [
            "kdialog",
            "--getexistingdirectory",
            start or os.path.expanduser("~"),
            "--title",
            prompt,
        ]
    return None


def pick_folder_http(body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """POST /fs/pick-folder {prompt, start?} → {path} | {cancelled: true}."""
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return 400, {"error": "prompt required"}
    prompt = prompt.strip()[:200]
    start = body.get("start")
    start = start if isinstance(start, str) and os.path.isdir(start) else None
    cmd = _pick_command(prompt, start)
    if cmd is None:
        return 501, {"error": "no folder dialog on this machine", "code": "no_display"}
    if not _pick_lock.acquire(blocking=False):
        return 409, {"error": "a folder dialog is already open", "code": "busy"}
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=_PICK_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return 200, {"cancelled": True, "reason": "timeout"}
    except OSError as e:
        return 501, {
            "error": f"folder dialog failed to start: {e}",
            "code": "no_dialog",
        }
    finally:
        _pick_lock.release()
    path = proc.stdout.strip()
    if proc.returncode != 0 or not path:
        return 200, {"cancelled": True}
    if len(path) > 1:
        path = path.rstrip("/\\")
    return 200, {"path": path}
