"""fault_gstapp_recording: 녹화 도중 gstApp 을 강제 종료한 뒤 녹화가 다시 되는지 보는 케이스.

보드 명령을 임시 폴더와 가짜 시계·프로세스를 상대로 실제 셸에서 돌린다. 진짜 프로세스는 죽이지 않는다.
"""
from __future__ import annotations

import dataclasses
import json
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from config import load_profile
from engine import Engine
from plan import execute_plan, load_plan
from setup import SetupManager
from ssh import SshClient

ROOT = Path(__file__).resolve().parents[1] / "profiles"
CASE = "fault_gstapp_recording"
PROFILE = load_profile(str(ROOT), case=CASE)
INJECT = PROFILE["setup"]["inject_command"]
SPEC, WATCH = PROFILE["checks"]["custom_commands"]
KILL = datetime(2027, 1, 2, 14, 5, 15)
UPTIME = 5000  # 종료할 때의 가동 시간
MINUTE = timedelta(minutes=1)
LOG = "var/log/cantops/local0.log"

# 시계·프로세스·ffprobe 를 흉내 낸다. due/<가동 시간>/ 의 파일은 그때가 되면 보드에 나타난다.
PRELUDE = r"""
FAKE='%s'; NOW=%d; UP=%d
tick() {
  echo "$UP.00 1.00" > "$FAKE/proc/uptime"
  for d in "$FAKE"/due/*; do
    n=${d##*/}; [ "$n" = "*" ] || [ "$n" -gt "$UP" ] || { cp -r "$d/." "$FAKE/"; rm -r "$d"; }
  done
}
sleep() { NOW=$((NOW + $1)); UP=$((UP + $1)); tick; }
date() { case "$1" in +%%s) echo $((NOW + $(cat "$FAKE/offset"))) ;; *) command date "$@" ;; esac; }
pgrep() { [ "$*" = "-x gstApp" ] && [ -s "$FAKE/pid" ] && cat "$FAKE/pid"; }
pkill() { echo "$* $NOW" >> "$FAKE/killed"; : > "$FAKE/pid"; }
nice() { shift 2; "$@"; }
logger() { :; }
ffprobe() { for last; do :; done; grep -v broken "$last"; }
tick
"""


class Board:
    """recording_min 분짜리 파일을 쓰던 보드. restart_sec 뒤에 gstApp 이 다시 뜬다 (None 이면 안 뜬다)."""

    def __init__(self, root, *, kill=KILL, restart_sec: int | None = 20, recording_min=1, channels=(0, 1, 2, 3),
                 silent=(), folder="mnt/sd_cam", ext="mp4", new_pid="200"):
        self.root, self.kill, self.recording_min, self.channels = root, kill, recording_min, channels
        self.folder, self.ext = folder, ext
        for name in ("due", "tmp", "proc/sys/kernel/random", "mnt/sd_cam", "dev/shm/recordings", "root/shared_v"):
            (root / name).mkdir(parents=True)
        self.put("offset", "0")
        self.put("pid", "")
        self.put("proc/sys/kernel/random/boot_id", "boot-a")
        self.put("tmp/pim_fault_recording", f"KILLED {kill:%s} {UPTIME} boot-a 100 {recording_min} "
                                            + " ".join(map(str, channels)))
        if restart_sec is not None:
            self.put("pid", new_pid, at=restart_sec)
            for start, sec in self.recordings(restart_sec):
                for ch in channels:
                    if ch not in silent:
                        self.record(start, ch, sec)

    def recordings(self, restart_sec):
        """재시작한 gstApp 이 쓰는 파일의 (시작 분, 길이). 첫 파일은 다음 분에서 잘린다 (gstApp main.cpp)."""
        opened = self.kill + timedelta(seconds=restart_sec)
        name = (opened + timedelta(seconds=1)).replace(second=0)
        cut = opened.replace(second=0) + MINUTE
        if name < cut:
            yield name, (cut - opened).total_seconds()
        for i in range(4):
            yield cut + i * self.recording_min * MINUTE, self.recording_min * 60

    def put(self, path, text, at=None):
        target = self.root / path if at is None else self.root / "due" / str(UPTIME + at) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{text}\n" if text else "")

    def record(self, start, ch, sec):
        """다 쓴 파일이 끝나고 5초 뒤 최종 폴더에 나타난다."""
        done = start.replace(second=0) + max(1, round(sec / 60)) * MINUTE
        self.put(f"{self.folder}/OHT1_{start:%Y%m%d_%H%M}00-ch{ch}.{self.ext}", f"{sec:.2f}",
                 at=int((done - self.kill).total_seconds()) + 5)

    def shell(self, command, at=60, shell="/bin/sh"):
        command = re.sub(r"(?<![\w.])/(?=(?:tmp/pim_|mnt/|dev/shm/|proc/|root/|opt/|var/log/))", f"{self.root}/", command)
        now = int((self.kill + timedelta(seconds=at)).timestamp())
        script = PRELUDE % (self.root, now, UPTIME + at) + command
        done = subprocess.run([shell, "-c", script + "\ntrue"], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def judge(self, spec=SPEC, **kwargs):
        """(합격 여부, 출력)."""
        output = self.shell(spec["command"], **kwargs)
        return bool(re.search(spec["expected_regex"], output)), output

    def log(self, *lines, name=LOG):
        """제품 로그. (종료하고 지난 초, 내용) 마다 한 줄이다."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{self.kill + timedelta(seconds=sec):%Y-%m-%d %H:%M:%S}.370 root[err] {text}\n"
                                for sec, text in lines))

    def waited(self):
        """종료하고 나서 판정이 끝날 때까지 걸린 시간(초)."""
        return float((self.root / "proc/uptime").read_text().split()[0]) - UPTIME


# --- 판정 ---

@pytest.mark.parametrize("recording_min", [1, 2, 5])
@pytest.mark.parametrize("restart_sec", [3, 20, 43, 44, 45, 50, 120, 200])
def test_board_that_records_again_passes(tmp_path, recording_min, restart_sec):
    passed, output = Board(tmp_path, recording_min=recording_min, restart_sec=restart_sec).judge()
    assert passed, output
    assert all(f" ch{ch}=14:0" in output.replace("=14", "=14:") for ch in range(4)), output


@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
def test_healthy_board_passes_without_waiting_for_the_limit(tmp_path, shell):
    board = Board(tmp_path)
    passed, output = board.judge(shell=shell)
    assert (passed, output) == (True, "OK ch0=1406(60s) ch1=1406(60s) ch2=1406(60s) ch3=1406(60s)")
    assert board.waited() < 130


@pytest.mark.parametrize("folder,ext", [("mnt/sd_cam", "ts"), ("dev/shm/recordings", "mp4")])
def test_both_final_folders_and_formats_count(tmp_path, folder, ext):
    passed, output = Board(tmp_path, folder=folder, ext=ext).judge()
    assert passed, output


def test_names_cross_midnight(tmp_path):
    passed, output = Board(tmp_path, kill=datetime(2027, 1, 2, 23, 59, 15)).judge()
    assert passed and "ch0=0000(60s)" in output, output


@pytest.mark.parametrize("restart_sec", [225, 400, None])
def test_recording_that_comes_back_too_late_fails(tmp_path, restart_sec):
    passed, output = Board(tmp_path, restart_sec=restart_sec).judge()
    assert not passed
    assert output.startswith("FAIL") and "ch0 no new recording" in output and "ch3 no new recording" in output
    assert ("did not restart" in output) is (restart_sec != 225)  # 400초면 판정이 끝난 뒤다


def test_one_channel_that_stays_silent_fails_by_name(tmp_path):
    passed, output = Board(tmp_path, silent=(2,)).judge()
    assert not passed
    assert "ch2 no new recording" in output and "ch0 no new" not in output and "ch0=1406(60s)" in output


def test_disabled_channel_is_not_expected(tmp_path):
    passed, output = Board(tmp_path, channels=(0, 3)).judge()
    assert passed and "ch1" not in output, output


def test_file_named_after_the_killed_minute_is_not_a_new_recording(tmp_path):
    board = Board(tmp_path, restart_sec=None)
    board.put("pid", "200", at=20)
    for ch in range(4):
        board.record(KILL.replace(second=0), ch, 25)
    passed, output = board.judge()
    assert not passed and "ch0 no new recording" in output, output


def test_old_process_that_survived_the_kill_fails(tmp_path):
    passed, output = Board(tmp_path, restart_sec=1, new_pid="100").judge()
    assert not passed and "gstApp did not restart" in output, output


@pytest.mark.parametrize("recording_min,minute", [(1, 5), (1, 6), (1, 8), (3, 3), (3, 5)])
def test_file_that_does_not_open_fails(tmp_path, recording_min, minute):
    board = Board(tmp_path, recording_min=recording_min)
    for path in tmp_path.glob(f"due/*/mnt/sd_cam/*_140{minute}00-ch1.mp4"):
        path.unlink()
    board.put(f"mnt/sd_cam/OHT1_20270102_140{minute}00-ch1.mp4", "broken")
    passed, output = board.judge()
    assert not passed and f"ch1 140{minute} does not open" in output, output


@pytest.mark.parametrize("name", ["OHT1_20270102_140400-ch1.mp4", "OHT1_20270102_140500-ch1.mp4.part",
                                  "OHT1_20270102_140500-ch1.srt"])
def test_other_files_are_not_opened(tmp_path, name):
    board = Board(tmp_path)
    board.put(f"mnt/sd_cam/{name}", "broken")
    passed, output = board.judge()
    assert passed, output


def test_reboot_fails_by_name(tmp_path):
    board = Board(tmp_path)
    board.put("proc/sys/kernel/random/boot_id", "boot-b", at=90)
    assert board.judge() == (False, "FAIL board rebooted")
    (tmp_path / "tmp/pim_fault_recording").unlink()
    assert board.judge() == (False, "FAIL no kill record (board rebooted?)")


@pytest.mark.parametrize("moved,passed", [(3600, False), (-3600, False), (60, False), (-60, False),
                                          (30, True), (-30, True)])
def test_clock_change_fails_by_name(tmp_path, moved, passed):
    board = Board(tmp_path)
    board.put("offset", str(moved), at=80)
    got, output = board.judge()
    assert got is passed
    assert passed or "board clock moved" in output


@pytest.mark.parametrize("recording_min", [1, 5])
def test_judging_ends_within_the_command_timeout(tmp_path, recording_min):
    board = Board(tmp_path, recording_min=recording_min, restart_sec=None)
    assert not board.judge()[0]
    assert board.waited() - 60 < SshClient("h", "u", "p").command_timeout - 30


# --- 되살리는 감시 ---

TICK_FAILED = "[CAM][chk_cam_operate.sh:1884] liveness tick failed rc=70"
RESTART = "[RST][chk_cam_operate.sh:1692] request gstapp_restart (retry=1 boot=0 total=1)"


def test_board_whose_watch_cannot_read_the_recovery_record_fails(tmp_path):
    """pim-package-jhw#193 의 재현: 감시가 8번 실패하고, 파일을 보는 감시가 47초 뒤에 gstApp 을 띄웠다."""
    board = Board(tmp_path, restart_sec=47)
    board.log(*((2 + 5 * i, TICK_FAILED) for i in range(8)), (47, RESTART))
    assert board.judge()[0]
    assert board.judge(WATCH) == (False, "FAIL liveness tick failed rc=70, 8 times")


@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
def test_only_this_failure_after_the_kill_counts(tmp_path, shell):
    board = Board(tmp_path)
    board.log((-3600, TICK_FAILED), (-1, TICK_FAILED), (3, TICK_FAILED.replace("70", "69")), (9, RESTART))
    assert board.judge(WATCH, shell=shell) == (True, "OK 2 lines")
    board.log((-1, RESTART), (0, TICK_FAILED))
    assert board.judge(WATCH, shell=shell) == (False, "FAIL liveness tick failed rc=70, 1 times")


def test_failure_in_the_log_that_was_rotated_away_counts(tmp_path):
    board = Board(tmp_path)
    board.log((3, TICK_FAILED), (4, TICK_FAILED), name=f"{LOG}-20270103")
    board.log((60, RESTART))
    assert board.judge(WATCH) == (False, "FAIL liveness tick failed rc=70, 2 times")


def test_watch_is_not_judged_without_a_log_or_a_kill(tmp_path):
    board = Board(tmp_path)
    assert board.judge(WATCH) == (False, "FAIL no log since the kill")
    board.log((-5, RESTART))
    assert board.judge(WATCH) == (False, "FAIL no log since the kill")
    board.log((5, RESTART))
    (tmp_path / "tmp/pim_fault_recording").write_text("NOT_KILLED gstApp not found\n")
    assert board.judge(WATCH) == (False, "FAIL gstApp was not killed")
    (tmp_path / "tmp/pim_fault_recording").unlink()
    assert board.judge(WATCH) == (False, "FAIL gstApp was not killed")


# --- 강제 종료 ---

def _ready(root, *, at=0, recording_min=1, enabled=(0, 1, 2, 3), open_channels=(0, 1, 2, 3), ext="mp4", pid="100"):
    """녹화 중인 보드. at 은 :15 를 기준으로 한 명령 시작 시각(초)."""
    board = Board(root, restart_sec=None)
    (root / "tmp/pim_fault_recording").write_text("KILLED old record\n")
    board.put("pid", pid)
    channels = [{"enable": ch in enabled} for ch in range(4)]
    board.put("root/shared_v/edgeconf_pim.json", json.dumps({"VHL_CAM": {
        "recording_time": recording_min, "i2c2": {"ch0": channels[0], "ch1": channels[1]},
        "i2c1": {"ch2": channels[2], "ch3": channels[3]}}}))
    (root / "proc/100/fd").mkdir(parents=True)
    for ch in open_channels:
        (root / f"proc/100/fd/{20 + ch}").symlink_to(f"/dev/shm/OHT1_20270102_140500-ch{ch}.{ext}.part")
    return board, lambda: board.shell(INJECT, at=at)


@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
@pytest.mark.parametrize("at,wait", [(0, 0), (-15, 15), (1, 59), (44, 16), (-1, 1)])
def test_kill_happens_15_seconds_into_a_minute(tmp_path, at, wait, shell):
    board, _ = _ready(tmp_path)
    assert board.shell(INJECT, at=at, shell=shell) == "KILLED"
    killed_at = int(KILL.timestamp()) + at + wait
    assert killed_at % 60 == 15
    assert (tmp_path / "killed").read_text() == f"-9 -x gstApp {killed_at}\n"
    assert (tmp_path / "tmp/pim_fault_recording").read_text() == (
        f"KILLED {killed_at} {UPTIME + at + wait} boot-a 100 1 0 1 2 3\n")
    assert board.waited() == at + wait + 60  # 다시 뜰 시간을 준 뒤에 다른 점검이 돈다


@pytest.mark.parametrize("change,shown", [
    ({"recording_min": 6}, "recording_time=6"), ({"recording_min": 0}, "recording_time=0"),
    ({"recording_min": None}, "recording_time=null"), ({"recording_min": 10}, "recording_time=10"),
    ({"enabled": ()}, "no enabled channel"), ({"pid": ""}, "gstApp not found"),
    ({"open_channels": (0, 1, 3)}, "ch2 was not being recorded"), ({"open_channels": ()}, "ch0 was not"),
])
def test_board_that_is_not_recording_is_left_alone(tmp_path, change, shown):
    board, inject = _ready(tmp_path, **change)
    assert shown in inject()
    assert not (tmp_path / "killed").exists()
    passed, output = board.judge()
    assert not passed and output.startswith("FAIL gstApp was not killed") and shown in output, output


def test_unreadable_settings_leave_the_board_alone(tmp_path):
    _, inject = _ready(tmp_path)
    (tmp_path / "root/shared_v/edgeconf_pim.json").write_text("{")
    assert "recording_time=unreadable" in inject()
    assert not (tmp_path / "killed").exists()


def test_disabled_channel_need_not_record(tmp_path):
    _, inject = _ready(tmp_path, enabled=(0, 3), open_channels=(0, 3), ext="ts", recording_min=5)
    assert inject() == "KILLED"
    assert (tmp_path / "tmp/pim_fault_recording").read_text().endswith(" 100 5 0 3\n")


def test_no_kill_without_a_record(tmp_path):
    _, inject = _ready(tmp_path)
    (tmp_path / "tmp/pim_fault_recording").unlink()
    (tmp_path / "tmp").rmdir()
    assert inject() == "ANCHOR_FAILED"
    assert not (tmp_path / "killed").exists()


def test_interrupted_injection_does_not_leave_an_old_record(tmp_path):
    board, _ = _ready(tmp_path)
    board.shell("sleep() { exit 0; }\n" + INJECT, at=-15)
    assert not (tmp_path / "killed").exists()
    assert board.judge() == (False, "FAIL no kill record (board rebooted?)")


def test_kill_then_judge_uses_the_same_record(tmp_path):
    board, inject = _ready(tmp_path)
    assert inject() == "KILLED"
    board.put("pid", "200")
    for start, sec in board.recordings(20):
        for ch in range(4):
            board.record(start, ch, sec)
    passed, output = board.judge()
    assert passed, output


# --- 케이스와 plan ---

@pytest.mark.parametrize("restarts,tick_failed", [(True, False), (True, True), (False, False)])
def test_plan_kills_once_judges_and_cleans_up(tmp_path, monkeypatch, restarts, tick_failed):
    board, _ = _ready(tmp_path)
    board.log((5, TICK_FAILED if tick_failed else RESTART))
    if restarts:
        board.put("pid", "200", at=20)
        for start, sec in board.recordings(20):
            for ch in range(4):
                board.record(start, ch, sec)
    board.put("opt/pim/bin/cam-recoveryctl", f"#!/bin/sh\necho 300 > {tmp_path}/pid")
    (tmp_path / "opt/pim/bin/cam-recoveryctl").chmod(0o755)
    board.put("proc/uptime", f"{UPTIME}.00 1.00")

    class Ssh:
        def run(self, command, **_kwargs):
            return board.shell(command, at=int(board.waited()))

        def check_connectivity(self, *_args, **_kwargs):
            return True

        def close(self):
            pass

    def engine(ssh, profile):
        made = Engine(ssh, profile)
        made.checks = [c for c in made.checks if c.name == "custom_commands"]
        return made

    monkeypatch.setattr("time.sleep", lambda _sec: None)
    plan = dataclasses.replace(load_plan(str(ROOT / "plans/fault_injection.yaml")), cases={"regression": [CASE]})
    [done] = execute_plan(plan, str(ROOT), ssh_factory=lambda *_a: Ssh(), setup_factory=SetupManager,
                          engine_factory=engine)
    assert done.passed is (restarts and not tick_failed), done
    assert done.error is None and done.retries_used == 0
    assert (tmp_path / "killed").read_text().count("-9 -x gstApp") == 1
    assert (tmp_path / "pid").read_text() == ("200\n" if restarts else "300\n")
    assert not (tmp_path / "tmp/pim_fault_recording").exists()


def test_case_kills_once_and_only_in_the_fault_plan():
    assert PROFILE["setup"]["single_injection"] is True
    assert INJECT.count("pkill") == 1
    assert "pkill" not in SPEC["command"] and "reboot " not in SPEC["command"]
    plans = [p.stem for p in (ROOT / "plans").glob("*.yaml")
             if CASE in str(yaml.safe_load(p.read_text())["cases"])]
    assert plans == ["fault_injection"]


@pytest.mark.parametrize("pid,expected,kept", [("200", "OK", False), ("", "FAIL", True)])
def test_cleanup_clears_the_record_only_when_gstapp_is_up(tmp_path, pid, expected, kept):
    board = Board(tmp_path, restart_sec=None)
    board.put("pid", pid)
    assert board.shell(PROFILE["teardown"]["recovery_verify_command"]) == expected
    assert (tmp_path / "tmp/pim_fault_recording").exists() is kept


def test_cleanup_restarts_gstapp_only_when_it_is_down():
    command = PROFILE["teardown"]["recovery_command"]
    assert command.startswith("pgrep -x gstApp >/dev/null || {")
    assert "cam-recoveryctl request gstapp_restart" in command and "pkill" not in command
