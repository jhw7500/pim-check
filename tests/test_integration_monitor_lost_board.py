"""
tests/test_integration_monitor_lost_board.py — 지켜보는 중 보드가 꺼지거나 재부팅하면 실패로 남는다.

모니터는 끊김을 만나면 최대 10분 복귀를 기다리고, 그 전에 모은 표본만으로 결과를 냈다.
그래서 보드가 돌아오지 않아도 앞 표본이 통과면 케이스가 통과했고, 표본이 하나도 없으면
빈 결과가 통과로 읽혔다. 저절로 재부팅한 뒤 돌아온 경우도 남지 않았다.
"""
from __future__ import annotations

import contextlib
import io
from unittest.mock import patch

import pytest

from engine import Engine
from plan import DEFAULT_EXECUTION, DEFAULT_GATE, Plan, _run_single_case, execute_plan
from verify_retry import run_verify_with_retry

BOOT_A = "11111111-1111-4111-8111-111111111111"
BOOT_B = "22222222-2222-4222-8222-222222222222"
DURATION = 300
# 접속 확인은 0, 6, …, 60, 66초에 온다. 첫 번째는 66초에 한 번만, 두 번째는 표본이 끝난 뒤에만 끊긴다.
SHORT_DROPS = [lambda t: 60 < t < 70, lambda t: DURATION - 4 < t < DURATION + 3]


class _Clock:
    """sleep 이 시간을 바로 넘기는 시계."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, sec):
        self.now += sec


class _Board:
    """down(t) 동안 접속되지 않고, reboot_at 뒤에는 다른 boot_id 를 주는 보드.

    plan 이 케이스를 시작할 때 하는 첫 접속 확인은 통과한다(실패하면 NO_SSH 로 따로 끝난다).
    """

    def __init__(self, clock, down=lambda t: False, reboot_at=None, boot_readable=lambda t: True):
        self.clock, self.down, self.reboot_at = clock, down, reboot_at
        self.boot_readable = boot_readable
        self.started = False

    def check_connectivity(self):
        if not self.started:
            self.started = True
            return True
        return not self.down(self.clock.now)

    def run(self, cmd, **_kwargs):
        now = self.clock.now
        if self.down(now) or "boot_id" not in cmd or not self.boot_readable(now):
            return None
        return BOOT_B if self.reboot_at is not None and now >= self.reboot_at else BOOT_A


class _Check:
    name = "process"

    def __init__(self, verdict=lambda t: (True, "OK"), clock=None):
        self.verdict, self.clock = verdict, clock

    def collect(self, _ssh, _config):
        self.clock.now += 1  # 점검에도 시간이 든다
        return {}

    def validate(self, _data, _config):
        return self.verdict(self.clock.now)


def _case(until_pass=False, verdict=lambda t: (True, "OK"), duration=DURATION, **board):
    """plan 이 케이스 하나를 판정하는 실제 경로를 지난다."""
    clock = _Clock()
    ssh = _Board(clock, **board)

    def factory(ssh_, profile):
        engine = Engine(ssh_, profile)
        engine.checks = [_Check(verdict, clock)]
        return engine

    profile = {"monitor": {"duration_sec": duration, "interval_sec": 5}, "checks": {}}
    with patch("engine.time", clock), patch("verify_retry.time", clock), \
            contextlib.redirect_stdout(io.StringIO()):
        results, passed, error = _run_single_case(
            ssh, profile, "case", factory, None, monitor_until_pass=until_pass)
    assert error is None
    return passed, {r["name"]: r["reason"] for r in results if not r["passed"]}


def test_board_that_never_comes_back_fails():
    passed, failed = _case(down=lambda t: t >= 30)
    assert not passed
    assert "BOARD_LOST" in failed["board_connection"]


def test_board_back_only_after_the_wait_gave_up_fails():
    """복귀 대기(10분)가 끝난 뒤 같은 부팅으로 응답해도 남은 창을 지켜보지 못했다."""
    passed, failed = _case(down=lambda t: 30 <= t < 30 + 2 * 5 + 600 + 2)
    assert not passed
    assert "BOARD_LOST" in failed["board_connection"]


def test_board_lost_before_the_first_sample_fails():
    passed, failed = _case(down=lambda _t: True)
    assert not passed
    assert "BOARD_LOST" in failed["board_connection"]


def test_no_sample_with_a_reachable_board_fails():
    """창이 한 표본 길이인데 그때만 끊기면 표본이 없다 — 빈 결과가 통과로 읽히지 않는다."""
    answers = iter([False, True, True])  # boot_id 는 읽히고, 표본을 뜨려는 접속 확인 두 번만 실패한다
    passed, failed = _case(down=lambda _t: next(answers, False), duration=5)
    assert not passed
    assert "NO_SAMPLES" in failed["board_connection"]


def test_board_lost_in_the_last_interval_fails():
    """마지막 표본 뒤에 꺼지면 복귀 대기에 들어가지 않고 창이 끝난다."""
    passed, failed = _case(down=lambda t: t >= DURATION - 4)
    assert not passed
    assert "BOARD_LOST" in failed["board_connection"]


@pytest.mark.parametrize("back_at", [70, 200])
def test_reboot_during_monitoring_fails(back_at):
    passed, failed = _case(down=lambda t: 60 < t < back_at, reboot_at=60)
    assert not passed
    assert BOOT_A in failed["board_connection"] and BOOT_B in failed["board_connection"]


def test_reboot_at_the_end_of_the_window_is_named_as_a_reboot():
    """창 끝에서 꺼져 늦게 돌아와도 복귀를 기다려 부팅을 대조한다."""
    passed, failed = _case(down=lambda t: DURATION - 4 < t < DURATION + 100, reboot_at=DURATION)
    assert not passed
    assert "BOARD_REBOOTED" in failed["board_connection"]


def test_reboot_before_the_all_pass_sample_fails_with_until_pass():
    """until_pass 는 전부 통과한 표본에서 바로 끝나므로 그 경로도 부팅을 대조한다."""
    passed, failed = _case(
        until_pass=True, down=lambda t: 20 < t < 80, reboot_at=20,
        verdict=lambda t: (t > 80, "OK" if t > 80 else "NEED_2_FINALIZES"))
    assert not passed
    assert "BOARD_REBOOTED" in failed["board_connection"]


@pytest.mark.parametrize("down", [lambda t: 60 < t < 200, *SHORT_DROPS])
def test_recovery_without_a_known_boot_fails(down):
    """끊긴 뒤 돌아왔지만 같은 부팅인지 확인하지 못하면, 한 번만 끊겼어도 통과시키지 않는다."""
    passed, failed = _case(down=down, boot_readable=lambda t: t < 60)
    assert not passed
    assert "BOARD_REBOOT_UNKNOWN" in failed["board_connection"]


def test_verify_retry_does_not_erase_the_reboot():
    """재부팅 직후의 '준비 중' 실패로 재시도해 전부 통과해도 재부팅은 남는다."""
    clock = _Clock()
    ssh = _Board(clock, down=lambda t: 60 < t < 200, reboot_at=60)
    engine = Engine(ssh, {"monitor": {"duration_sec": DURATION, "interval_sec": 5}, "checks": {}})
    engine.checks = [_Check(
        lambda t: (not 200 <= t < DURATION, "NEED_2_FINALIZES" if 200 <= t < DURATION else "OK"), clock)]
    with patch("engine.time", clock), patch("verify_retry.time", clock), \
            contextlib.redirect_stdout(io.StringIO()):
        results, collected, _total = run_verify_with_retry(engine, ssh, DURATION)
    assert collected == 1  # 재시도가 실제로 돌았다
    assert [r["name"] for r in results if not r["passed"]] == ["board_connection"]


def _retried_case(tmp_path, verdict=lambda t: (True, "OK"), duration=DURATION, **board):
    """case_retry 2 인 plan 으로 케이스 하나를 돌린다. 시도가 이어지는 동안 보드와 시계는 하나다."""
    (tmp_path / "cases").mkdir()
    (tmp_path / "base.yaml").write_text(
        "target: {host: 192.0.2.1, user: u, password: p}\n"
        f"monitor: {{duration_sec: {duration}, interval_sec: 5}}\nchecks: {{}}\n")
    (tmp_path / "cases" / "case_a.yaml").write_text("{}\n")
    clock = _Clock()
    ssh = _Board(clock, **board)
    ssh.close = lambda: None

    def factory(ssh_, profile):
        engine = Engine(ssh_, profile)
        engine.checks = [_Check(verdict, clock)]
        return engine

    plan = Plan(
        name="retry", description="", version=1, cases={"regression": ["case_a"]},
        execution={**DEFAULT_EXECUTION, "case_retry": 2, "retry_wait_sec": 90},
        gate=dict(DEFAULT_GATE), reports=[])
    with patch("engine.time", clock), patch("verify_retry.time", clock), \
            patch("plan.time.sleep", clock.sleep), contextlib.redirect_stdout(io.StringIO()):
        [execution] = execute_plan(plan, str(tmp_path), lambda *_a: ssh, engine_factory=factory)
    return execution


@pytest.mark.parametrize("board, reason", [
    ({"down": lambda t: 60 < t < 200, "reboot_at": 60}, "BOARD_REBOOTED"),
    ({"down": lambda t: 30 <= t < 700}, "BOARD_LOST"),
    ({"down": SHORT_DROPS[0], "boot_readable": lambda t: t < 60 or t > 400}, "BOARD_REBOOT_UNKNOWN"),
])
def test_case_retry_does_not_erase_a_lost_board(tmp_path, board, reason):
    """다시 돌리면 통과할 보드라도, 지켜보는 중 꺼졌거나 재부팅했으면 그 시도로 끝난다."""
    execution = _retried_case(tmp_path, **board)
    assert not execution.passed
    assert execution.retries_used == 0
    [failed] = [r for r in execution.results if not r["passed"]]
    assert failed["name"] == "board_connection" and reason in failed["reason"]
    assert execution.earlier_failures == []


def test_other_failures_are_retried_and_keep_their_reason(tmp_path):
    """다른 실패는 지금처럼 다시 돌리고, 통과해도 앞 시도마다 실패 이유를 한 줄씩 남긴다."""
    execution = _retried_case(
        tmp_path, verdict=lambda t: (t > 750, "OK" if t > 750 else "bad value"))
    assert execution.passed
    assert execution.retries_used == 2
    assert execution.earlier_failures == ["process: bad value"] * 2


def test_window_without_a_sample_is_retried(tmp_path):
    """보드는 그대로인데 표본만 못 모은 것은 보드가 꺼진 것이 아니므로 다시 돌린다."""
    answers = iter([False, True, True])
    execution = _retried_case(tmp_path, duration=5, down=lambda _t: next(answers, False))
    assert execution.passed
    assert execution.retries_used == 1
    assert ["NO_SAMPLES" in text for text in execution.earlier_failures] == [True]


@pytest.mark.parametrize("board", [
    {},                                           # 끊김 없음
    {"down": SHORT_DROPS[0]},                     # 한 번만 끊김
    {"down": lambda t: 60 < t < 200},             # 오래 끊겼지만 같은 부팅으로 돌아옴
    {"down": SHORT_DROPS[1]},                     # 창 끝의 짧은 끊김
    {"down": lambda t: DURATION - 4 < t < DURATION + 100},  # 창 끝에서 오래 끊겼지만 같은 부팅
    {"boot_readable": lambda t: False},           # 끊기지 않았으면 boot_id 를 못 읽어도 통과
])
def test_same_boot_still_passes(board):
    assert _case(**board) == (True, {})
