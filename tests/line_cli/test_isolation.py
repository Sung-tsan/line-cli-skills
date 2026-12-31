"""The test suite must never reach a real `line` installed on this machine."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from linecore import runner
from linecore.config import defaults

from .helpers import IS_WINDOWS, SCRIPTS


@pytest.fixture
def installed_outside_sandbox(tmp_path_factory, monkeypatch):
    """A stand-in for a real install: a known install path outside this test's tmp dir.

    HOME / LOCALAPPDATA point at it, so it is found before any real system path. If the guard
    is ever removed, these tests therefore fail without executing the machine's own `line`.
    """
    home = tmp_path_factory.mktemp("real_install")
    if IS_WINDOWS:
        binary = home / "line-cli" / "bin" / "line.exe"
    else:
        binary = home / ".local" / "bin" / "line"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    assert runner.known_install_paths()[0] == binary
    return binary


def test_in_process_discovery_ignores_installs_outside_the_sandbox(installed_outside_sandbox):
    assert runner.find_line(defaults()) is None
    assert runner.run_line(["chats", "--json"]).error.kind == "binary_missing"


def test_spawned_script_ignores_installs_outside_the_sandbox(installed_outside_sandbox):
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "lineq.py"), "run", "--", "chats", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=os.environ.copy(),
    )
    assert json.loads(proc.stdout)["error"]["kind"] == "binary_missing", proc.stderr
