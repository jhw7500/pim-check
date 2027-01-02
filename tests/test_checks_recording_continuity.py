"""
tests/test_checks_recording_continuity.py - 최근 N분 녹화 파일 판정

보드는 가짜다. 파일 목록과 ffprobe 길이를 정해 두고, 보드 시각을 옮기며 판정을 본다. 수집 명령은
임시 폴더를 상대로 실제 셸에서도 돌려 본다.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timedelta

import pytest

import verify_retry
from checks import recording_continuity as rc
from checks.recording import RecordingCheck
from plan import execute_plan, load_plan
from tests.test_plans_read_only import PROFILES, writes
from verify_retry import is_stabilization_reason

PLAN = f"{PROFILES}/plans/recording_continuity.yaml"
NOW = datetime(2027, 1, 2, 14, 40, 20)
CONFIG = {"recording": {"session_progress": "required", "continuity": {"window_min": 30}}}


class Board:
    """켜진 채널마다 recording_min 분짜리 파일을 이어서 남기는 보드."""

    def __init__(self, now=NOW, uptime_min=600, recording_min=1, channels=(0, 1, 2, 3), folder="/mnt/sd_cam"):
        self.now, self.boot, self.recording_min = now, now - timedelta(minutes=uptime_min), recording_min
        self.enabled = [n in channels for n in range(4)]
        self.folder, self.commands = folder, []
        self.missing, self.duration = set(), {}  # {(채널, "HH:MM")}, {(채널, "HH:MM"): 길이 또는 None}

    def clock(self, moment):
        """그 순간 보드 시계가 가리킨 시각."""
        return moment

    def files(self):
        """끝난 지 1분이 지난 파일의 (경로, 채널, 시작 시각). 부팅한 분의 것부터다."""
        length = timedelta(minutes=self.recording_min)
        start = self.boot.replace(second=0)
        while start + length + timedelta(minutes=1) <= self.now:
            name = self.clock(start)
            for ch in range(4):
                if self.enabled[ch] and (ch, f"{name:%H:%M}") not in self.missing:
                    yield f"{self.folder}/VD3001_{name:%Y%m%d_%H%M}00-ch{ch}.mp4", ch, f"{name:%H:%M}"
            start += length

    def run(self, command, *_args, **_kwargs):
        self.commands.append(command)
        if command == rc.state_command():
            return (f"N={self.clock(self.now):%Y%m%d%H%M%S}\nU={int((self.now - self.boot).total_seconds())}\n"
                    f"E={json.dumps([self.recording_min, *self.enabled])}\n")
        if command.startswith("find "):
            # 수정 시각은 녹화가 끝난 시각이다
            since = self.clock(self.now) - timedelta(minutes=int(re.search(r"-mmin -(\d+) ", command)[1]) + self.recording_min)
            return "".join(f"F={path}\n" for path, _ch, _at in self.files()
                           if datetime.strptime(path[-23:-8], "%Y%m%d_%H%M%S") > since)
        if command.startswith("for f in "):
            known = {path: self.duration.get((ch, at), 60.0 * self.recording_min) for path, ch, at in self.files()}
            return "".join(f"{p}\t{'' if known[p] is None else known[p]}\n"
                           for p in re.findall(r"/\S+\.mp4", command))
        return "1"

    def check_connectivity(self, *_args, **_kwargs):
        return True

    def close(self):
        pass


class ClockSet(Board):
    """가동 after 뒤에 시계를 ahead 만큼 앞으로 맞추는 보드. 그 전에 시작한 파일은 옛 시각의 이름이다."""

    def __init__(self, after, ahead, **kwargs):
        super().__init__(**kwargs)
        self.set_at, self.ahead = self.boot + after, ahead

    def clock(self, moment):
        return moment if moment >= self.set_at else moment - self.ahead


def judge(board, config=CONFIG):
    check = RecordingCheck()
    return check.validate(check.collect(board, config), config)


@pytest.mark.parametrize("board, files", [
    (Board(), 30), (Board(channels=(2,)), 30), (Board(folder="/dev/shm/recordings"), 30),
    (Board(folder="/mnt/sd_cam/recycle/20270102_14"), 30), (Board(now=datetime(2027, 1, 2, 0, 10, 5)), 30),
    (Board(recording_min=3), 11),  # 14:05 부터 보므로 14:04 에 시작한 파일도 걸친다
])
def test_unbroken_recording_passes(board, files):
    passed, reason = judge(board)
    assert passed, reason
    for n in range(4):
        assert (f"ch{n} {files} files" in reason) is board.enabled[n]


def test_result_names_the_judged_minutes():
    """14:40:20 에 150초를 빼면 14:37 까지 끝난 파일을 본다."""
    assert judge(Board())[1].startswith("OK (14:07~14:36, ch0 30 files, ")


@pytest.mark.parametrize("missing, shown", [
    ([(2, "14:20")], "ch2 no recording for 1 min: 14:20"),
    ([(2, "14:07"), (2, "14:20"), (2, "14:21"), (2, "14:36")], "ch2 no recording for 4 min: 14:07, 14:20~14:21, 14:36"),
    ([(0, "14:20"), (3, "14:30")], "ch0 no recording for 1 min: 14:20; ch3 no recording for 1 min: 14:30"),
])
def test_missing_minutes_fail(missing, shown):
    board = Board()
    board.missing.update(missing)
    passed, reason = judge(board)
    assert (passed, reason) == (False, shown)
    assert not is_stabilization_reason(reason)


@pytest.mark.parametrize("at", ["14:06", "14:37"])
def test_minutes_outside_the_window_are_not_judged(at):
    board = Board()
    board.missing.add((1, at))
    assert judge(board)[0]


def test_long_files_cover_every_minute_they_hold():
    """3분짜리 파일이 하나 빠지면 3분이 빈다."""
    board = Board(recording_min=3)
    lost = [at for _path, ch, at in board.files() if ch == 1 and "14:15" <= at <= "14:17"]
    board.missing.add((1, lost[0]))
    assert judge(board)[1].startswith("ch1 no recording for 3 min: ")


@pytest.mark.parametrize("length, shown", [
    (None, "ch1 1 files do not open: 14:20"),
    (54.9, "ch1 1 files are not 60s ±5s: 14:20=54.9s"),
    (65.1, "ch1 1 files are not 60s ±5s: 14:20=65.1s"),
    (55.0, None), (65.0, None),
])
def test_file_length_is_checked(length, shown):
    board = Board()
    board.duration[1, "14:20"] = length
    passed, reason = judge(board)
    assert passed is (shown is None)
    assert shown is None or reason == shown


@pytest.mark.parametrize("length, shown", [
    (None, "ch0 1 files do not open: 13:50"),
    (120.0, "ch0 1 files are not 600s ±5s: 13:50=120.0s"),
])
def test_file_that_began_before_the_window_is_opened(length, shown):
    """10분짜리 파일이면 13:50 에 시작한 파일이 구간의 첫 두 분(13:58, 13:59)을 담는다."""
    board = Board(recording_min=10)
    board.duration[0, "13:50"] = length
    assert judge(board) == (False, shown)


def test_many_bad_files_are_shortened():
    board = Board()
    board.duration.update({(0, f"14:{m}"): None for m in range(10, 17)})
    assert judge(board)[1] == "ch0 7 files do not open: 14:10, 14:11, 14:12, 14:13, 14:14 and 2 more"


def test_young_board_waits_without_opening_files():
    board = Board(uptime_min=20)
    passed, reason = judge(board)
    assert not passed and is_stabilization_reason(reason)
    assert reason.startswith("no gap in the first 13 min since boot, 17 more min to cover 30 min")
    assert not [c for c in board.commands if "ffprobe" in c]


def test_gap_on_a_young_board_fails_without_waiting():
    board = Board(uptime_min=20)
    board.missing.add((3, "14:30"))
    passed, reason = judge(board)
    assert not passed and not is_stabilization_reason(reason)
    assert reason == "ch3 no recording for 1 min: 14:30"


def test_minutes_right_after_boot_are_not_judged():
    """부팅 직후 3분은 짧거나 없어도 된다."""
    board = Board(uptime_min=37)
    early = [(ch, f"14:0{m}") for ch in range(4) for m in range(3, 7)]
    board.missing.update(early)
    assert judge(board)[0]


@pytest.mark.parametrize("state, shown, wait", [
    (None, "board clock or uptime not read", True),
    ("N=20270102144020\nU=\nE=[1,true,true,true,true]", "board clock or uptime not read", True),
    ("N=20270102144020\nU=36000\nE=", "edgeconf unreadable", False),
    ("N=20270102144020\nU=36000\nE=[null,true,true,true,true]", "edgeconf unreadable", False),
    ("N=20270102144020\nU=36000\nE=[1,true,null,true,true]", "edgeconf unreadable", False),
    ("N=20270102144020\nU=36000\nE=[1,false,false,false,false]", "no enabled channel", False),
])
def test_unreadable_board_never_passes(state, shown, wait):
    class Broken(Board):
        def run(self, command, *_args, **_kwargs):
            return state

    passed, reason = judge(Broken())
    assert not passed and reason.startswith(shown)
    assert is_stabilization_reason(reason) is wait


def test_no_file_list_fails():
    class NoFiles(Board):
        def files(self):
            return iter(())

    assert judge(NoFiles())[1].startswith("ch0 no recording for 30 min: 14:07~14:36; ch1 ")


def test_check_is_off_without_the_setting():
    board = Board()
    assert judge(board, {"recording": {"session_progress": None}}) == (True, "Skipped (no expected value configured)")
    assert board.commands == ["journalctl -t gstApp -b --no-pager -n 200 2>/dev/null"]


# --- 수집 명령을 실제 셸에서 ---

def _shell(command, tmp_path):
    for path in ("/mnt/sd_cam", "/dev/shm/recordings", rc.EDGECONF_PATH):
        command = command.replace(path, f"{tmp_path}{path}")
    env = {**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=20, env=env)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_commands_collect_from_a_real_shell(tmp_path):
    """최근 파일만, 세 폴더에서, 이름이 같으면 SD 의 것을 고르고, 안 열리는 파일을 구분한다."""
    def put(path, minutes_old=0, text="60.02"):
        path = tmp_path / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        then = datetime.now().timestamp() - minutes_old * 60
        os.utime(path, (then, then))

    put("mnt/sd_cam/V_20270102_143000-ch0.mp4")
    put("dev/shm/recordings/V_20270102_143000-ch0.mp4")
    put("dev/shm/recordings/V_20270102_143100-ch0.ts")
    put("mnt/sd_cam/recycle/20270102_14/V_20270102_142900-ch0.mp4")
    put("mnt/sd_cam/V 1_20270102_143200-ch0.mp4", text="broken")
    put("mnt/sd_cam/V_20270102_120000-ch0.mp4", minutes_old=120)
    put("mnt/sd_cam/event/evt_20270102_143300-ch0.mp4")
    put("mnt/sd_cam/V_20270102_143400-ch0.mp4.part")
    put("bin/ffprobe", text='#!/bin/sh\nfor last; do :; done\ngrep -v broken "$last"\n')
    (tmp_path / "bin/ffprobe").chmod(0o755)

    found = [line[2:].replace(str(tmp_path), "") for line in
             _shell(rc.files_command(33), tmp_path).splitlines()]
    assert found.index("/dev/shm/recordings/V_20270102_143000-ch0.mp4") \
        < found.index("/mnt/sd_cam/V_20270102_143000-ch0.mp4")
    assert sorted(f for f in found if not f.endswith(".part")) == [
        "/dev/shm/recordings/V_20270102_143000-ch0.mp4", "/dev/shm/recordings/V_20270102_143100-ch0.ts",
        "/mnt/sd_cam/V 1_20270102_143200-ch0.mp4", "/mnt/sd_cam/V_20270102_143000-ch0.mp4",
        "/mnt/sd_cam/recycle/20270102_14/V_20270102_142900-ch0.mp4"]
    opened = _shell(rc.probe_command(["/mnt/sd_cam/V 1_20270102_143200-ch0.mp4",
                                      "/mnt/sd_cam/V_20270102_143000-ch0.mp4"]), tmp_path)
    assert [line.split("\t")[1] for line in opened.splitlines()] == ["", "60.02"]


def test_part_files_are_not_recordings():
    assert not rc._NAME.search("/mnt/sd_cam/V_20270102_143400-ch0.mp4.part")


@pytest.mark.parametrize("conf, expected", [
    ({"recording_time": 2, "i2c2": {"ch0": {"enable": True}, "ch1": {"enable": False}},
      "i2c1": {"ch2": {"enable": False}, "ch3": {"enable": True}}}, (2, ["ch0", "ch3"])),
    (None, (None, None)),
])
def test_state_comes_from_the_settings_file(conf, expected, tmp_path):
    path = tmp_path / rc.EDGECONF_PATH.lstrip("/")
    path.parent.mkdir(parents=True)
    if conf:
        path.write_text(json.dumps({"VHL_CAM": conf}))
    data = rc._parse(_shell(rc.state_command(), tmp_path))
    assert (data["recording_min"], data["channels"]) == expected
    assert abs(datetime.strptime(data["now"], "%Y%m%d%H%M%S") - datetime.now()) < timedelta(seconds=30)
    assert data["uptime_sec"] > 0


def test_commands_work_without_any_folder(tmp_path):
    assert _shell(rc.files_command(33), tmp_path) == ""


def test_commands_only_read_the_board():
    for command in (rc.state_command(), rc.files_command(33), rc.probe_command(["/a b.mp4"])):
        assert not writes(command), command


# --- 플랜으로 ---

@pytest.fixture
def run_plan(monkeypatch):
    """보드 시각을 sleep 만큼 옮기며 플랜을 돌려 (마지막 점검의 결과, 걸린 분) 을 돌려준다."""
    def _run(board, *others):
        began = board.now

        def sleep(sec):
            board.now += timedelta(seconds=sec)

        monkeypatch.setattr(verify_retry.time, "sleep", sleep)
        monkeypatch.setattr(verify_retry.time, "time", lambda: board.now.timestamp())
        plan = load_plan(PLAN)

        def factory(ssh, profile):
            engine = OnlyRecording(ssh, profile)
            engine.checks.extend(others)
            return engine

        [done] = execute_plan(plan, PROFILES, ssh_factory=lambda *_a: board, engine_factory=factory)
        assert len(done.results) == 1 + len(others)
        result = done.results[-1]
        return result, (board.now - began).total_seconds() / 60
    return _run


def OnlyRecording(ssh, profile):
    """recording 만 도는 Engine. 다른 체크의 가짜 응답을 꾸미지 않는다."""
    from engine import Engine
    engine = Engine(ssh, profile)
    engine.checks = [c for c in engine.checks if c.name == "recording"]
    engine._read_boot_id = lambda: None
    engine._board_failure = lambda *_a: None
    return engine


def test_plan_passes_an_old_board_at_once(run_plan):
    result, minutes = run_plan(Board())
    assert result["passed"] and minutes == 0


@pytest.mark.parametrize("second", [0, 29, 30, 59])
@pytest.mark.parametrize("recording_min", [1, 10, 30])
def test_plan_judges_at_once_from_the_uptime_it_states(recording_min, second, run_plan):
    """플랜 설명의 "켜진 지 (35 + 2 x recording_time)분"."""
    now = NOW.replace(second=second)
    result, minutes = run_plan(Board(now=now, uptime_min=35 + 2 * recording_min, recording_min=recording_min))
    assert result["passed"] and minutes == 0
    assert run_plan(Board(now=now, uptime_min=33 + 2 * recording_min, recording_min=recording_min))[1] > 0


@pytest.mark.parametrize("lost", ["missing", None, 480.0])
def test_first_file_after_boot_is_not_judged(lost, run_plan):
    """부팅(13:54)하고 3분 안에 시작한 파일은 없거나 안 열리거나 짧아도 된다."""
    board = Board(uptime_min=46, recording_min=10)
    if lost == "missing":
        board.missing.add((0, "13:54"))
    else:
        board.duration[0, "13:54"] = lost
    result, _minutes = run_plan(board)
    assert result["passed"], result["reason"]


@pytest.mark.parametrize("recording_min, passed", [(12, True), (14, False)])
def test_plan_cannot_fill_the_window_of_a_new_board_with_long_files(recording_min, passed, run_plan):
    result, _minutes = run_plan(Board(uptime_min=0, recording_min=recording_min))
    assert result["passed"] is passed
    assert passed or is_stabilization_reason(result["reason"])


EVERY_OTHER = [f"14:{m:02d}" for m in range(7, 37, 2)]


@pytest.mark.parametrize("gaps, shown", [
    ([(2, "14:07")], "ch2 no recording for 1 min: 14:07"),
    ([(2, "14:07"), (3, "14:09")], "ch2 no recording for 1 min: 14:07; ch3 no recording for 1 min: 14:09"),
    ([(2, at) for at in EVERY_OTHER],
     "ch2 no recording for 15 min: 14:07, 14:09, 14:11, 14:13, 14:15 and 10 more"),
])
def test_gap_seen_once_stays_until_the_end(gaps, shown, run_plan):
    """처음 읽은 구간은 14:07 부터다. 다시 읽는 동안 앞의 빈 분이 밀려나 통과하면 안 된다."""
    board = Board()
    board.missing.update(gaps)
    result, minutes = run_plan(board)
    assert (result["passed"], result["reason"], minutes) == (False, shown, 2)


@pytest.mark.parametrize("length", [None, 30.0])
def test_bad_file_seen_once_stays_until_the_end(length, run_plan):
    board = Board()
    board.duration.update({(1, at): length for at in ("14:07", "14:09")})
    result, minutes = run_plan(board)
    assert not result["passed"] and "14:07" in result["reason"] and minutes == 2


def test_gap_that_was_only_misread_passes(run_plan):
    """한 번 목록을 못 읽은 것이면 다음에 같은 구간을 다시 읽어 통과한다."""
    class Hiccup(Board):
        def run(self, command, *args, **kwargs):
            failed = command.startswith("find ") and not any(c.startswith("find ") for c in self.commands)
            output = super().run(command, *args, **kwargs)
            return None if failed else output

    result, minutes = run_plan(Hiccup())
    assert result["passed"] and minutes == 1
    assert result["reason"].startswith("OK (14:07~14:37, ch0 31 files, ")


AHEAD = [timedelta(seconds=20), timedelta(minutes=5, seconds=40), timedelta(hours=1), timedelta(days=1096),
         -timedelta(minutes=5, seconds=40), -timedelta(hours=1)]


@pytest.mark.parametrize("second", [0, 20, 59])
@pytest.mark.parametrize("after_sec", [90, 130, 175, 205])
@pytest.mark.parametrize("ahead", AHEAD)
def test_clock_set_before_the_recording_does_not_fail_a_good_board(ahead, after_sec, second, run_plan):
    """가동 1분에 처음 읽고, 판정할 녹화가 시작되기 전에 시계가 맞춰진다."""
    now = NOW.replace(second=second)
    result, minutes = run_plan(ClockSet(timedelta(seconds=after_sec), ahead, now=now, uptime_min=1))
    assert result["passed"], result["reason"]
    assert minutes - run_plan(Board(now=now, uptime_min=1))[1] in (0, 1)


@pytest.mark.parametrize("second", [0, 59])
@pytest.mark.parametrize("after_sec", [70, 130, 205])
@pytest.mark.parametrize("ahead", [AHEAD[0], AHEAD[2], AHEAD[5]])
@pytest.mark.parametrize("recording_min", [2, 3, 10])
def test_clock_set_while_a_long_file_is_written_does_not_fail_a_good_board(
        recording_min, ahead, after_sec, second, run_plan):
    """시계가 바뀔 때 쓰고 있던 파일은 옛 시각의 이름으로 몇 분 더 이어진다."""
    result, _minutes = run_plan(ClockSet(timedelta(seconds=after_sec), ahead, now=NOW.replace(second=second),
                                         uptime_min=1, recording_min=recording_min))
    assert result["passed"], result["reason"]


@pytest.mark.parametrize("second", [0, 59])
@pytest.mark.parametrize("after_sec", [0, 50, 170])
@pytest.mark.parametrize("ahead", [AHEAD[0], AHEAD[2], AHEAD[5]])
@pytest.mark.parametrize("recording_min, uptime_min", [(1, 1), (3, 5), (3, 39), (5, 1), (5, 41), (10, 1), (10, 46), (10, 55)])
def test_clock_set_before_the_first_read_does_not_fail_a_good_board(
        recording_min, uptime_min, ahead, after_sec, second, run_plan):
    """부팅하고 3분 안에 시계가 맞춰진 것은 그 뒤에 읽기 시작해서는 알 수 없다."""
    result, _minutes = run_plan(ClockSet(timedelta(seconds=after_sec), ahead, now=NOW.replace(second=second),
                                         uptime_min=uptime_min, recording_min=recording_min))
    assert result["passed"], result["reason"]


def test_clock_set_later_but_before_the_first_read_shows_as_a_gap(run_plan):
    """플랜 설명의 "빠진 분으로 나올 수 있다"."""
    result, _minutes = run_plan(ClockSet(timedelta(minutes=10), timedelta(hours=1), uptime_min=37))
    assert not result["passed"] and "no recording for" in result["reason"]


@pytest.mark.parametrize("second", [0, 20, 59])
@pytest.mark.parametrize("recording_min, passed", [(12, True), (15, False)])
def test_plan_states_the_longest_file_for_a_clock_set_after_boot(recording_min, passed, second, run_plan):
    """플랜 설명의 "12분을 넘거나". 누락이 아니라 시간 부족으로 끝난다."""
    result, _minutes = run_plan(ClockSet(timedelta(seconds=205), timedelta(hours=1), now=NOW.replace(second=second),
                                         uptime_min=1, recording_min=recording_min))
    assert result["passed"] is passed
    assert passed or is_stabilization_reason(result["reason"])


MOVED = "board clock changed or board rebooted during the recording"


@pytest.mark.parametrize("ahead", AHEAD[1:])
def test_clock_set_during_the_recording_fails_by_name(ahead, run_plan):
    result, minutes = run_plan(ClockSet(timedelta(minutes=10), ahead, uptime_min=1))
    assert not result["passed"] and minutes <= 12
    assert result["reason"] == f"{MOVED} (moved {abs(int(ahead.total_seconds()))}s)"


@pytest.mark.parametrize("ahead", [*AHEAD, timedelta(seconds=50), timedelta(seconds=90), timedelta(minutes=3)])
def test_clock_change_does_not_hide_a_gap(ahead, run_plan):
    """첫 구간의 맨 앞 분이 비었고, 두 번째로 읽기 전에 시계가 바뀐다."""
    board = ClockSet(timedelta(minutes=600, seconds=30), ahead, now=NOW + ahead)
    board.missing.add((2, "14:07"))
    result, _minutes = run_plan(board)
    assert not result["passed"]
    small = abs(ahead) < timedelta(minutes=1)
    assert result["reason"].startswith("ch2 no recording for 1 min: 14:07" if small else MOVED)


@pytest.mark.parametrize("uptime_min, waits", [(600, False), (10, False), (1, True)])
def test_reboot_during_the_recording_fails(uptime_min, waits):
    """판정할 녹화가 시작되기 전의 재부팅이면 새로 기다린다."""
    board = Board(uptime_min=uptime_min)
    judge(board)
    board.now += timedelta(minutes=2)
    board.boot = board.now - timedelta(seconds=30)
    for _again in range(2):
        passed, reason = judge(board)
        assert not passed and is_stabilization_reason(reason) is waits
        assert reason.startswith(MOVED) is not waits


def test_every_connection_chooses_its_own_window():
    judge(Board())
    assert judge(Board(now=NOW + timedelta(hours=1)))[1].startswith("OK (15:07~15:36, ")


def test_plan_waits_until_the_window_is_full(run_plan):
    result, minutes = run_plan(Board(uptime_min=5))
    assert result["passed"], result["reason"]
    assert 30 <= minutes <= 33


class Other:
    """시험을 시작하고 정한 분 동안만 실패하는 다른 점검."""
    name = "other"

    def __init__(self, board, since, until):
        self.board = board
        self.since, self.until = (board.now + timedelta(minutes=m) for m in (since, until))

    def collect(self, *_args):
        return {}

    def validate(self, *_args):
        return (not self.since <= self.board.now < self.until, "TEMP 95")


@pytest.mark.parametrize("before_full", [10, 3])
def test_other_failure_that_ended_the_wait_is_not_read_away(before_full, run_plan):
    """구간을 기다리다 다른 점검이 세 번 이어서 실패해 끝났으면, 바로 돌아와도 지우거나 통과로 바꾸지 않는다."""
    _result, full = run_plan(Board(uptime_min=20))
    board = Board(uptime_min=20)
    since = full - before_full
    result, minutes = run_plan(board, Other(board, since, since + 2.5))
    assert not result["passed"] and result["reason"] == "TEMP 95"
    assert minutes == since + 2


def test_other_failure_that_comes_back_does_not_end_the_wait(run_plan):
    board = Board(uptime_min=20)
    result, minutes = run_plan(board, Other(board, 5, 6.5))
    assert result["passed"] and minutes == run_plan(Board(uptime_min=20))[1]


def test_plan_stops_early_on_a_gap(run_plan):
    board = Board(uptime_min=20)
    board.missing.add((3, "14:30"))
    result, minutes = run_plan(board)
    assert not result["passed"] and "ch3 no recording" in result["reason"]
    assert minutes <= 3


def test_plan_fails_when_the_recording_stops_later(run_plan):
    """기다리는 동안 생긴 빈 분도 잡는다."""
    board = Board(uptime_min=5)
    board.missing.add((0, "14:55"))
    result, minutes = run_plan(board)
    assert not result["passed"] and "ch0 no recording for 1 min: 14:55" in result["reason"]
    assert 15 <= minutes <= 25
