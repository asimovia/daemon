"""test_health_home.py — py-1.38.2: `/health.home` names where the daemon
lives and how to start it.

The daemon is ONE process per machine. The cockpit's no-daemon screen used
to list a start command per known PROJECT — eight rows, eight folders, none
of them the one the daemon is installed in. Now the daemon says so itself
on every health answer, and the cockpit remembers it for the day it is down.
"""

from __future__ import annotations

from pathlib import Path


def test_health_names_the_server_home_and_a_start_command(daemon) -> None:
    r = daemon.get("/health")
    assert r.status_code == 200, r.text
    home = r.json().get("home")
    assert isinstance(home, dict), r.text
    assert home["path"] and Path(home["path"]).is_dir()
    # The test daemon runs from the source checkout (no `.meshkore/scripts/`
    # in its own path), so the home is its boot root — never `~`.
    assert (
        Path(home["path"]) == daemon.work.resolve() or Path(home["path"]) != Path.home()
    )
    assert home["start"].startswith(f'cd "{home["path"]}" && ')
    # A test daemon has no meshctl.sh, so the plain interpreter form.
    assert home["start"].endswith("python3 .meshkore/scripts/daemon.py")
    assert home["resident"] in (True, False)
    # A stop command always comes with the start one.
    assert home["stop"]
