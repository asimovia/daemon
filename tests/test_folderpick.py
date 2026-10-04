"""PICK1 — POST /fs/pick-folder: native folder dialog for the Add-a-project wizard."""

import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import folderpick  # noqa: E402


def _run_returning(stdout, code=0):
    def run(cmd, **kw):
        run.cmd = cmd
        return types.SimpleNamespace(returncode=code, stdout=stdout, stderr="")

    return run


def test_picked_folder_returns_path_without_trailing_slash(monkeypatch):
    monkeypatch.setattr(folderpick, "_pick_command", lambda p, s: ["dialog"])
    monkeypatch.setattr(subprocess, "run", _run_returning("/Users/me/work/\n"))
    assert folderpick.pick_folder_http({"prompt": "Pick"}) == (
        200,
        {"path": "/Users/me/work"},
    )


def test_cancel_is_not_an_error(monkeypatch):
    monkeypatch.setattr(folderpick, "_pick_command", lambda p, s: ["dialog"])
    monkeypatch.setattr(subprocess, "run", _run_returning("", code=1))
    assert folderpick.pick_folder_http({"prompt": "Pick"}) == (200, {"cancelled": True})


def test_headless_host_answers_501(monkeypatch):
    monkeypatch.setattr(folderpick, "_pick_command", lambda p, s: None)
    status, body = folderpick.pick_folder_http({"prompt": "Pick"})
    assert status == 501 and body["code"] == "no_display"


def test_second_dialog_while_one_is_open_is_refused(monkeypatch):
    monkeypatch.setattr(folderpick, "_pick_command", lambda p, s: ["dialog"])
    folderpick._pick_lock.acquire()
    try:
        status, body = folderpick.pick_folder_http({"prompt": "Pick"})
    finally:
        folderpick._pick_lock.release()
    assert status == 409 and body["code"] == "busy"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS command shape")
def test_macos_command_quotes_prompt_and_start(tmp_path):
    cmd = folderpick._pick_command('Pick "x"', str(tmp_path))
    assert cmd[0] == "osascript"
    assert '\\"x\\"' in cmd[-1] and str(tmp_path) in cmd[-1]


def test_start_that_is_not_a_folder_is_ignored(monkeypatch):
    seen = {}

    def cmd(prompt, start):
        seen["start"] = start
        return ["dialog"]

    monkeypatch.setattr(folderpick, "_pick_command", cmd)
    monkeypatch.setattr(subprocess, "run", _run_returning("/x"))
    folderpick.pick_folder_http({"prompt": "Pick", "start": "/no/such/dir; rm -rf ~"})
    assert seen["start"] is None


def test_missing_prompt_is_400_and_opens_nothing(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("dialog opened"))
    assert folderpick.pick_folder_http({})[0] == 400
