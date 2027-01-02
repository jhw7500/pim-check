"""
tests/test_checks_frame_watch.py - 12시간 감시(frame_flow.watch_hours) 판정

보드는 가짜다. 시각을 sleep 만큼 옮기면 켜진 채널의 프레임 수가 그만큼 늘고, 정해 둔 시각에 재부팅하거나
gstApp 이 재시작한다. 실제 Engine 으로 플랜을 통째로 돌리되 frame_flow 만 남긴다. 수집 명령은 임시 폴더를
상대로 실제 셸에서도 돌려 본다.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta

import pytest

import verify_retry
from checks import frame_watch as fw
from checks.frame_flow import EDGECONF_PATH, FrameFlowCheck
from config import load_profile
from engine import Engine
from plan import execute_plan, list_plans, load_plan
from ssh import SshConnectionError
from tests.test_plans_read_only import PROFILES, writes
from verify_retry import is_stabilization_reason

PLAN = f"{PROFILES}/plans/long_watch.yaml"
PATH = "/run/pim-camera/gstApp.json"
H = 3600


class Board:
    """켜진 채널마다 설정한 fps 로 프레임이 쌓이는 보드. 시각은 감시를 시작한 뒤의 초다."""

    def __init__(self, fps=30, channels=(0, 1, 2, 3)):
        self.now, self.fps, self.enabled = 0, fps, [n in channels for n in range(4)]
        self.reboots, self.restarts = [], []  # 그 일이 일어난 시각
        self.slow = []        # (채널, 시작, 끝, 그동안의 fps)
        self.codes = []       # (채널, 시작, 끝, gstApp 이 프레임 수 대신 알린 코드)
        self.frozen = []      # (시작, 끝): gstApp.json 이 그대로인 동안
        self.offline = []     # (시작, 끝): 접속되지 않는 동안
        self.edits = []       # (시각, [fps, enable...]): edgeconf 를 고친 때
        self.rss = lambda now: 120000 + now // H * 100
        self.commands = []

    def _in(self, spans, now=None):
        return any(a <= (self.now if now is None else now) < b for a, b in spans)

    def _frames(self, ch, since, until):
        """since 부터 until 까지 채널에 쌓인 프레임 수."""
        total = (until - since) * self.fps
        for n, a, b, fps in self.slow:
            if n == ch:
                total -= max(0, min(until, b) - max(since, a)) * (self.fps - fps)
        return total

    def snapshot(self):
        at = self.now
        for a, b in self.frozen:
            if a <= at < b:
                at = a
        boots = [t for t in self.reboots if t <= at]
        starts = [t for t in self.reboots + self.restarts if t <= at]
        booted, started = max(boots, default=-90000), max(starts, default=-80000)
        observations = []
        for n in range(4):
            code = next((c for ch, a, b, c in self.codes if ch == n and a <= at < b), None)
            if not self.enabled[n]:
                code = "DISABLED"
            evidence = ([{"name": "configured", "value": False}] if code else
                        [{"name": "enc_queue_input", "value": round(self._frames(n, started, at))}])
            observations.append({"block": "gstreamer", "scope": {"kind": "channel", "id": f"ch{n}"},
                                 "status": "FAIL" if code else "OK", "code": code or "NONE", "evidence": evidence})
        return {"boot_id": f"{len(boots):08d}-0000-4000-8000-000000000000", "pid": 1000 + len(starts),
                "sequence": at, "observed_monotonic_ms": (at - booted) * 1000, "observations": observations}

    def conf(self):
        return next((c for at, c in reversed(self.edits) if at <= self.now), [self.fps, *self.enabled])

    def run(self, command, *_args, **_kwargs):
        if self._in(self.offline):
            raise SshConnectionError("no route")
        self.commands.append(command)
        if command == "cat /proc/sys/kernel/random/boot_id":
            return self.snapshot()["boot_id"]
        assert command == fw.watch_command(PATH)
        clock = datetime(2027, 1, 3, 20, 0) + timedelta(seconds=self.now)
        return (f"N={clock:%m-%d %H:%M}\nS={json.dumps(self.snapshot())}\nE={json.dumps(self.conf())}\n"
                f"R={self.rss(self.now)}")

    def check_connectivity(self, *_args, **_kwargs):
        return not self._in(self.offline)

    def close(self):
        pass


def OnlyFrames(ssh, profile):
    engine = Engine(ssh, profile)
    engine.checks = [c for c in engine.checks if c.name == "frame_flow"]
    return engine


@pytest.fixture
def run_plan(monkeypatch):
    """보드 시각을 sleep 만큼 옮기며 플랜을 돌려 (결과 목록, 걸린 초) 를 돌려준다. 읽는 데는 took 초가 든다."""
    def _run(board, took=7, engine_factory=OnlyFrames):
        def sleep(sec):
            board.now += sec

        real = board.run

        def run(command, *args, **kwargs):
            output = real(command, *args, **kwargs)
            board.now += took if command == fw.watch_command(PATH) else 0
            return output

        board.run = run
        monkeypatch.setattr(verify_retry.time, "sleep", sleep)
        monkeypatch.setattr(verify_retry.time, "time", lambda: 1e9 + board.now)
        monkeypatch.setattr(verify_retry.time, "monotonic", lambda: 5e5 + board.now)
        [done] = execute_plan(load_plan(PLAN), PROFILES, ssh_factory=lambda *_a: board, engine_factory=engine_factory)
        assert not done.error
        return done, board.now
    return _run


def _frame(done):
    return next(r for r in done.results if r["name"] == "frame_flow")


# --- 이상이 없을 때 ---

@pytest.mark.parametrize("board", [Board(), Board(fps=15, channels=(2,)), Board(fps=60, channels=(0, 3))])
def test_healthy_board_passes_after_twelve_hours(board, run_plan):
    done, sec = run_plan(board)
    result = _frame(done)
    assert done.passed, result["reason"]
    assert 12 * H <= sec <= 12 * H + 3 * 67
    for n in range(4):
        assert (f"ch{n} {board.fps}.0fps" in result["reason"]) is board.enabled[n]


def test_result_keeps_every_reading_and_the_memory(run_plan):
    done, _sec = run_plan(Board(channels=(0, 1)))
    result = _frame(done)
    assert result["reason"] == (
        "OK (watched 12.0h, 646 readings up to 67s apart, lowest ch0 30.0fps, ch1 30.0fps (expected 30fps), "
        "gstApp RSS 120000kB->121200kB)")
    readings = result["data"]["readings"]
    assert len(readings) == 646
    assert readings[0] == "01-03 20:01, rss 120000kB"
    assert readings[1] == "01-03 20:02, ch0 30.0fps, ch1 30.0fps, rss 120000kB"
    assert readings[-1] == "01-04 08:01, ch0 30.0fps, ch1 30.0fps, rss 121200kB"
    json.dumps(result)


def test_slow_reads_still_end_within_the_plan(run_plan):
    """한 번 읽는 데 1분이 걸려도 정한 시간 안에 끝난다."""
    done, sec = run_plan(Board(), took=60)
    assert done.passed and sec < load_plan(PLAN).case_overrides["monitor"]["duration_sec"]


@pytest.mark.parametrize("fps, passed", [(27.0, True), (26.9, False), (45, True)])  # 높은 것은 보지 않는다
def test_ten_percent_is_the_limit(fps, passed, run_plan):
    board = Board()
    board.slow = [(2, 0, 20 * H, fps)]
    done, _sec = run_plan(board)
    assert done.passed is passed, _frame(done)["reason"]


# --- 이상이 한 번 있을 때: 12시간을 채우고 실패한다 ---

def _dip(board):
    board.slow = [(2, 5 * H, 5 * H + 60, 15)]


def _reboot(board):
    board.reboots = [7 * H]


def _restart(board):
    board.restarts = [3 * H]


def _stopped(board):
    board.slow = [(1, 11 * H, 20 * H, 0)]


def _pipeline_error(board):
    board.codes = [(3, 2 * H, 2 * H + 90, "GSTREAMER_PIPELINE_ERROR")]


def _turned_off(board):
    board.codes = [(0, 11.9 * H, 20 * H, "DISABLED")]


def _edited(board):
    board.edits = [(4 * H, [15, True, True, True, True])]


@pytest.mark.parametrize("happen, shown", [
    (_dip, "ch2 below 27fps 2x: 01-04 01:00 "),
    (_reboot, "board rebooted 1x: 01-04 03:00; "),
    (_restart, "gstApp restarted 1x: 01-03 23:00 (pid 1000->1001); "),
    (_stopped, "ch1 below 27fps 55x: 01-04 07:01 1.3fps, 01-04 07:02 0.0fps, "),
    (_pipeline_error, "ch3 no frame count 1x: 01-03 22:00 GSTREAMER_PIPELINE_ERROR; "),
    (_turned_off, "ch0 no frame count 7x: 01-04 07:54 DISABLED, "),
    (_edited, "edgeconf fps or channels changed 1x: 01-04 00:00 ([30, True, True, True, True]->[15, "),
])
def test_one_problem_fails_after_the_full_watch(happen, shown, run_plan):
    board = Board()
    happen(board)
    done, sec = run_plan(board)
    result = _frame(done)
    assert not done.passed and not result["passed"]
    assert result["reason"].startswith(shown), result["reason"]
    assert "; watched 12.0h, " in result["reason"] and not is_stabilization_reason(result["reason"])
    assert 12 * H <= sec <= 12 * H + 6 * 67, "이상을 본 뒤에도 12시간을 채우고, 그 뒤에는 바로 끝난다"
    assert len(result["data"]["readings"]) > 600


def test_lowest_fps_is_kept_after_the_channel_recovers(run_plan):
    board = Board()
    _dip(board)
    done, _sec = run_plan(board)
    lowest = _frame(done)["data"]["lowest_fps"]
    assert lowest["ch2"] < 27 and lowest["ch0"] == 30.0


def test_reboot_is_not_also_reported_as_a_restart(run_plan):
    board = Board()
    _reboot(board)
    done, _sec = run_plan(board)
    assert list(_frame(done)["data"]["problems"]) == ["board rebooted"]
    assert "BOARD_REBOOTED" in next(r for r in done.results if r["name"] == "board_connection")["reason"]


def test_many_problems_are_counted_and_the_line_stays_short(run_plan):
    board = Board()
    board.restarts = [h * H for h in range(1, 12)]
    done, _sec = run_plan(board)
    reason = _frame(done)["reason"]
    assert "gstApp restarted 11x: " in reason and " and 6 more; " in reason
    assert len(_frame(done)["data"]["problems"]["gstApp restarted"]) == 11 and len(reason) < 600


@pytest.mark.parametrize("fps", [15, 30])
def test_every_minute_of_the_watch_is_covered(fps, run_plan):
    """20초 동안 프레임이 끊기면 언제 끊겨도 잡힌다. 읽는 순간만 보면 대부분 놓친다."""
    for at in range(6 * H, 6 * H + 140, 7):
        board = Board(fps=fps)
        board.slow = [(0, at, at + 20, 0)]
        done, _sec = run_plan(board)
        assert not done.passed, at


# --- 기다리는 동안 ---

def test_each_reading_is_reported_while_waiting():
    """중간에 끊겨도 이벤트 기록에 그때까지의 fps, 메모리, 이상이 남는다."""
    board, check = Board(channels=(0,)), FrameFlowCheck()
    board.restarts = [90]
    config = {"frame_flow": {"enabled": True, "path": PATH, "fps_tolerance_pct": 10, "watch_hours": 12}}
    reasons = []
    for board.now in (0, 60, 120):
        passed, reason = check.validate(check.collect(board, config), config)
        assert not passed and is_stabilization_reason(reason)
        reasons.append(reason)
    assert reasons[0].startswith(f"watch not started, {PATH} not present or not updating")
    assert reasons[1].startswith("01-03 20:01, rss 120000kB (watched 0.0h of 12h) — ")
    assert "; gstApp restarted 1x: 01-03 20:02 (pid 1000->1001) — " in reasons[2]


def test_lost_connection_is_not_a_fault_of_the_board(run_plan):
    """접속이 5분 끊겨도 부팅과 gstApp 이 그대로면 이어서 센다."""
    board = Board()
    board.offline = [(5 * H, 5 * H + 300)]
    done, _sec = run_plan(board)
    assert done.passed, _frame(done)["reason"]
    assert _frame(done)["data"]["max_gap_sec"] > 300


def test_frames_lost_while_disconnected_are_still_counted(run_plan):
    board = Board()
    board.offline = [(5 * H, 5 * H + 300)]
    board.slow = [(1, 5 * H + 60, 5 * H + 180, 0)]
    done, _sec = run_plan(board)
    assert _frame(done)["reason"].startswith("ch1 below 27fps 1x: ")


def test_file_that_stops_updating_fails_at_the_end(run_plan):
    """gstApp 이 죽어 파일만 남으면 마지막으로 바뀐 시각을 적고 실패한다."""
    board = Board()
    board.restarts, board.frozen = [3 * H], [(6 * H, 20 * H)]
    done, _sec = run_plan(board)
    assert not done.passed
    assert _frame(done)["reason"] == (f"{PATH} not updated since 01-04 02:00; "
                                      "gstApp restarted 1x: 01-03 23:00 (pid 1000->1001)")


def test_one_missed_update_is_not_a_fault(run_plan):
    board = Board()
    board.frozen = [(6 * H, 6 * H + 130)]
    done, _sec = run_plan(board)
    assert done.passed, _frame(done)["reason"]
    assert sum("no reading" in r for r in _frame(done)["data"]["readings"]) == 1


def test_settings_that_cannot_be_read_once_are_not_a_change(run_plan):
    board = Board()
    board.edits = [(6 * H, None), (6 * H + 70, [30, True, True, True, True])]
    done, _sec = run_plan(board)
    assert done.passed, _frame(done)["reason"]


# --- 시작하지 못할 때 ---

def _no_channel(board):
    board.enabled = [False] * 4


def _dead(board):
    board.frozen = [(-1, 20 * H)]


def _one_silent(board):
    board.codes = [(2, 0, 20 * H, "DISABLED")]


def _bad_conf(board):
    board.edits = [(0, [0, True, True, True, True])]


@pytest.mark.parametrize("happen, shown", [
    (_no_channel, "no enabled channel"),
    (_dead, f"{PATH} not present or not updating"),
    (_one_silent, "no frames from ch2 (DISABLED)"),
    (_bad_conf, "edgeconf unreadable: fps or ch0..ch3 enable"),
])
def test_watch_that_cannot_start_ends_in_minutes(happen, shown, run_plan):
    board = Board()
    happen(board)
    done, sec = run_plan(board)
    assert not done.passed
    assert _frame(done)["reason"] == f"watch not started in 300s, {shown}"
    assert sec < 600


@pytest.mark.parametrize("until, took, passed", [
    (260, 7, True),     # 275초에 다 읽은 값에서 보인다
    (310, 7, False),    # 342초에 다 읽은 값에서 처음 보인다
    (350, 7, False),    # 실패로 정해진 뒤에 들어온다
    (280, 11.9, True),  # 299.5초에 다 읽은 값에서 보인다
    (280, 12, False),   # 300초에 다 읽은 값에서 처음 보인다
])
def test_watch_starts_only_from_a_reading_within_the_start_wait(until, took, passed, run_plan):
    """5분 안에 읽은 값에서 프레임이 보이지 않았으면, 그 뒤에 읽은 값으로는 시작하지 않는다."""
    board = Board()
    board.codes = [(2, 0, until, "DISABLED")]
    done, sec = run_plan(board, took=took)
    assert done.passed is passed and (sec < 600) is not passed
    assert passed or _frame(done)["reason"] == "watch not started in 300s, no frames from ch2 (DISABLED)"


def test_first_reading_slower_than_the_start_wait_fails_by_name(run_plan):
    done, _sec = run_plan(Board(), took=301)
    assert _frame(done)["reason"] == f"watch not started in 300s, {PATH} not present or not updating"


def test_restart_before_the_watch_starts_is_not_counted(run_plan):
    """막 켜진 보드에서 프레임이 들어오기 전의 재시작은 세지 않는다."""
    board = Board()
    board.restarts = [90]
    board.codes = [(3, 0, 130, "DISABLED")]
    done, _sec = run_plan(board)
    assert done.passed, _frame(done)["reason"]


# --- 다른 점검과 함께 돌 때 ---

class Other:
    """정한 시각에만 실패하는 다른 점검."""
    name = "other"

    def __init__(self, board, *spans):
        self.board, self.spans = board, spans

    def collect(self, *_args):
        return {}

    def validate(self, *_args):
        return (not self.board._in(self.spans), "TEMP 95")


def _with(other):
    def factory(ssh, profile):
        engine = OnlyFrames(ssh, profile)
        engine.checks.append(other)
        return engine
    return factory


def test_other_check_that_keeps_failing_ends_the_watch_early(run_plan):
    """플랜 설명의 "같은 이유로 세 번 이어서 실패하면". 그때까지의 기록은 남는다."""
    board = Board()
    done, sec = run_plan(board, engine_factory=_with(Other(board, (2 * H, 20 * H))))
    assert not done.passed and sec < 2 * H + 600
    assert len(_frame(done)["data"]["readings"]) > 100


@pytest.mark.parametrize("since, until", [(2 * H, 2 * H + 240), (43080, 43230)], ids=["middle", "before-the-end"])
def test_failure_that_ended_the_watch_is_not_read_away(since, until, run_plan):
    """세 번 이어서 실패해 끝났으면, 그 점검이 바로 돌아와도 다시 읽어 지우거나 통과로 바꾸지 않는다."""
    board = Board()
    done, sec = run_plan(board, engine_factory=_with(Other(board, (since, until))))
    assert not done.passed and sec < until
    assert [r["reason"] for r in done.results if r["name"] == "other"] == ["TEMP 95"]


def test_verdict_does_not_change_while_waiting_for_other_checks(run_plan):
    """12시간이 찬 순간 다른 점검이 잠깐 실패하면 한 번 더 보지만, 감시 기록은 그대로다."""
    board = Board()
    board.restarts = [12 * H + 100]
    done, sec = run_plan(board, engine_factory=_with(Other(board, (12 * H, 12 * H + 90))))
    assert done.passed, _frame(done)["reason"]
    assert sec > 12 * H + 90


# --- 플랜과 명령 ---

def test_long_watch_is_only_run_by_its_own_plan():
    """매일 도는 plan 과 --all 에서는 12시간 감시가 켜지지 않는다."""
    using = []
    for name in list_plans(PROFILES):
        plan = load_plan(f"{PROFILES}/plans/{name}.yaml")
        if ((plan.case_overrides.get("checks") or {}).get("frame_flow") or {}).get("watch_hours"):
            using.append(name)
    assert using == ["long_watch"]
    profile = load_profile(PROFILES, case="frame_observe_only")
    assert profile["checks"]["frame_flow"]["enabled"] and "watch_hours" not in profile["checks"]["frame_flow"]
    assert profile["monitor"]["duration_sec"] == 0 and "setup" not in profile


def _shell(tmp_path, snap, conf):
    path, edge = tmp_path / "gstApp.json", tmp_path / "edgeconf_pim.json"
    if snap is not None:
        path.write_text(snap)
    if conf is not None:
        edge.write_text(json.dumps(conf))
    command = fw.watch_command(str(path)).replace(EDGECONF_PATH, str(edge))
    done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, timeout=10)
    assert done.returncode == 0 and done.stderr == ""
    return fw._parse(done.stdout.strip())


def test_command_reads_a_real_file(tmp_path):
    board = Board(channels=(0, 2))
    snap = {**board.snapshot(), "pid": os.getpid()}
    conf = {"VHL_CAM": {"fps": 30, "i2c2": {"ch0": {"enable": True}, "ch1": {"enable": False}},
                        "i2c1": {"ch2": {"enable": True}, "ch3": {"enable": False}}}}
    at, seen, read, rss = _shell(tmp_path, json.dumps(snap, indent=1), conf)
    assert datetime.strptime(f"2027-{at}", "%Y-%m-%d %H:%M")
    assert seen == snap and read == [30, True, False, True, False] and rss > 1000


@pytest.mark.parametrize("snap", [None, "", "{", "[]", '{"pid": 999999999}'])
def test_command_and_reader_survive_a_bad_file(snap, tmp_path):
    _at, seen, conf, rss = _shell(tmp_path, snap, None)
    assert (seen, conf, rss) == (None, None, None)


@pytest.mark.parametrize("output", [None, "", "garbage", "S=1\nE=2\nR=x"])
def test_unreadable_output_is_no_reading(output):
    assert fw._parse(output)[1:] == (None, None, None)


def test_command_only_reads_the_board():
    assert not writes(fw.watch_command(PATH))
