"""fault_gstapp_crash: the new-PID check must follow the respawn wait.

`setup` waits only 2 s after the kill, so a PID check placed first can report a
missing process although gstApp respawns within the allowed 60 s.
"""
from __future__ import annotations

import pathlib

import yaml

PROFILE = (pathlib.Path(__file__).resolve().parents[1]
           / "profiles" / "cases" / "fault_gstapp_crash.yaml")


def test_pid_change_is_checked_after_waiting_for_respawn():
    names = [row["name"] for row in
             yaml.safe_load(PROFILE.read_text())["checks"]["custom_commands"]]
    assert names.index("gstApp respawned within 60s") < names.index(
        "gstApp PID changed after injected crash")
