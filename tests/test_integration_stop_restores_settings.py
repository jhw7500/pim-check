"""시험을 중지하면 어느 단계였든 보드 설정이 시험 전 값으로 돌아오는지 본다.

SSH 너머의 보드만 가짜다. 신호 처리기, 설정 변경·복원, 플랜 실행은 진짜 코드를 쓴다.
"""
from __future__ import annotations

import base64
import json
import signal
import types

import pytest

import pim_check
import plan as plan_mod
import setup
from ssh import SshConnectionError

EDGE, BAK = setup.EDGECONF_PATH, setup.EDGECONF_BACKUP
ORIGINAL, CASE = 30, 15


class Board:
    """재부팅에 90초 걸리는 보드. 부팅할 때 config_guard 처럼 현재 설정을 .bak 으로 복사한다."""

    boot_id_readable = True

    def __init__(self, stop_when, max_stops):
        self.now, self.down_until, self.boot, self.reboots = 0.0, -1.0, 1, 0
        self.files = {EDGE: json.dumps({"fps": ORIGINAL})}
        self.stop_when, self.max_stops, self.stops, self.answers = stop_when, max_stops, 0, 0

    @property
    def fps(self):
        return json.loads(self.files[EDGE])["fps"]

    def sleep(self, sec):
        was_down = self.now < self.down_until
        self.now += sec
        if was_down and self.now >= self.down_until:
            self.boot += 1
            self.files[BAK] = self.files[EDGE]

    def maybe_stop(self, where):
        """where 단계에 이르면 중지 신호를 보낸다. 처음은 SIGTERM, 그다음은 Ctrl+C."""
        if where == self.stop_when and self.stops < self.max_stops:
            self.stops += 1
            signal.raise_signal(signal.SIGTERM if self.stops == 1 else signal.SIGINT)

    # --- SshClient 자리 ---
    def preflight_check(self):
        return []

    def close(self):
        pass

    def check_connectivity(self, *_a, **_k):
        if self.now < self.down_until:
            self.sleep(3)
            self.maybe_stop("보드가 꺼진 동안" if self.reboots == 1 else "복원 재부팅 중")
            return False
        if self.reboots == 1 and self.boot == 2:
            self.answers += 1
            if self.answers == 2:  # 첫 응답은 복귀 확인, 둘째부터 안정화다
                self.maybe_stop("보드가 돌아온 직후")
        return True

    def run(self, cmd, retries=0, retry_wait=None, connect_timeout=None):
        for attempt in range(1 + retries):
            if self.now >= self.down_until:
                return self._do(cmd)
            self.sleep(connect_timeout or 15)
            if attempt < retries:
                self.sleep(retry_wait or 1)
        raise SshConnectionError("down")

    def _do(self, cmd):
        if cmd == "reboot":
            self.reboots += 1
            self.down_until = self.now + 90
        elif "boot_id" in cmd:
            return f"{self.boot:08d}-0000-0000-0000-000000000000" if self.boot_id_readable else ""
        elif cmd.startswith("printf '%s' '"):
            self.files[EDGE] = base64.b64decode(cmd.split("'")[3]).decode()
            self.maybe_stop("원본을 쓴 직후")
            return "OK"
        elif cmd.startswith("mkdir -p"):
            self.files[BAK] = self.files[EDGE]
            return "OK"
        elif "base64 -w0" in cmd:
            self.maybe_stop("원본을 저장하는 중")
            return base64.b64encode(self.files[BAK if "backup" in cmd else EDGE].encode()).decode()
        elif cmd.startswith("jq --argjson"):
            self.files[EDGE] = json.dumps({"fps": CASE})
            self.maybe_stop("설정을 쓴 직후")
        elif cmd.startswith("jq"):
            return json.dumps([str(self.fps)]) if "tojson" in cmd else str(self.fps)
        return ""


def use_board_clock(monkeypatch, board):
    monkeypatch.setattr(setup, "time", types.SimpleNamespace(
        sleep=board.sleep, monotonic=lambda: board.now, time=lambda: board.now))


@pytest.fixture
def run(monkeypatch):
    """(경로, 중지 시점) 으로 시험을 돌려 (보드, 끝난 모양) 을 돌려준다."""
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}

    def _run(path, stop_when, cases=("a",), max_stops=1):
        board = Board(stop_when, max_stops)
        profile = {"target": {"host": "192.0.2.1", "user": "u", "password": "p"},
                   "monitor": {"duration_sec": 0}, "checks": {},
                   "setup": {"edgeconf_changes": {".fps": CASE}, "reboot_after": True, "stabilize_sec": 20}}

        def verify(*_a, **_k):
            board.maybe_stop("검사 중")
            return [], 1, 1

        def load(*_a, **_k):
            return json.loads(json.dumps(profile))

        use_board_clock(monkeypatch, board)
        monkeypatch.setattr("verify_retry.run_verify_with_retry", verify)
        monkeypatch.setattr(pim_check, "run_verify_with_retry", verify)
        monkeypatch.setattr(pim_check, "load_profile", load)
        monkeypatch.setattr("config.load_profile", load)
        monkeypatch.setattr(pim_check, "SshClient", lambda *_a: board)
        monkeypatch.setattr(pim_check, "list_cases", lambda **_k: list(cases))
        pim_check._install_graceful_exit_handlers()
        try:
            if path == "plan":
                monkeypatch.setattr(plan_mod, "resolve_cases", lambda *_a: [("regression", c) for c in cases])
                done = plan_mod.execute_plan(
                    plan_mod.Plan("p", "", 1, {}, dict(plan_mod.DEFAULT_EXECUTION), {}, []), "profiles", ssh_factory=lambda *_a: board, setup_factory=setup.SetupManager)
                return board, [e.passed for e in done]
            args = ["--all"] if path == "all" else ["--case", "a"]
            return board, pim_check.main([*args, "--quiet"])
        except KeyboardInterrupt:
            return board, "중지"

    yield _run
    for sig, handler in old.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize("path, end", [("case", 0), ("plan", [True])])
def test_run_without_a_stop_restores_the_settings(run, path, end):
    board, got = run(path, None)
    assert got == end and board.fps == ORIGINAL and board.reboots == 2


@pytest.mark.parametrize("path", ["case", "plan"])
@pytest.mark.parametrize("when", ["설정을 쓴 직후", "보드가 꺼진 동안", "검사 중"])
def test_stop_restores_the_settings(run, path, when):
    board, got = run(path, when)
    assert board.stops == 1 and got == "중지"
    assert board.fps == ORIGINAL
    assert board.now >= board.down_until  # 되돌린 설정으로 부팅까지 마쳤다


@pytest.mark.parametrize("path", ["case", "plan"])
def test_pressing_stop_again_does_not_cut_the_wait_for_the_reboot(run, path):
    board, got = run(path, "보드가 꺼진 동안", max_stops=3)
    assert board.stops == 3 and got == "중지"
    assert board.fps == ORIGINAL


@pytest.mark.parametrize("path", ["case", "plan"])
@pytest.mark.parametrize("readable", [True, False])
def test_stop_after_the_board_is_back_does_not_wait_for_another_reboot(run, monkeypatch, path, readable):
    """boot_id 를 못 읽으면 접속 단절을 봐야 새 부팅으로 친다. 이미 본 단절을 버리면 20분을 더 기다린다."""
    monkeypatch.setattr(Board, "boot_id_readable", readable)
    monkeypatch.setattr(setup.SetupManager, "_diagnose_network", lambda _self: "unknown")
    board, got = run(path, "보드가 돌아온 직후")
    assert board.stops == 1 and got == "중지"
    assert board.fps == ORIGINAL and board.reboots == 2
    assert board.now < 400  # 90초 재부팅 두 번과 안정화


def test_stop_at_the_reboot_command_waits_for_that_reboot(monkeypatch):
    """앞선 재부팅에서 본 접속 단절을 이번 재부팅의 것으로 치지 않는다."""
    class SlowToShutDown(Board):
        boot_id_readable = False
        down_from = 0.0

        def check_connectivity(self, *a, **k):
            return self.now < self.down_from or super().check_connectivity(*a, **k)

        def _do(self, cmd):
            out = super()._do(cmd)
            if cmd == "reboot":
                self.down_from, self.down_until = self.now + 30, self.now + 120
                if self.reboots == 2:
                    raise KeyboardInterrupt
            return out

    board = SlowToShutDown(None, 0)
    use_board_clock(monkeypatch, board)
    manager = setup.SetupManager(board)
    manager.reboot_and_wait(0)
    assert board.boot == 2
    with pytest.raises(KeyboardInterrupt):
        manager.reboot_and_wait(0)
    assert board.boot == 3


def test_stop_during_the_final_restore_of_a_plan_keeps_its_results(run):
    board, got = run("plan", "복원 재부팅 중")
    assert board.stops == 1 and got == [True]
    assert board.fps == ORIGINAL and board.reboots == 2


@pytest.mark.parametrize("when", ["원본을 쓴 직후", "복원 재부팅 중"])
def test_stop_during_the_restore_finishes_it_and_then_stops(run, when):
    """--all 은 복원 중에 중지해도 다음 케이스를 시작하지 않는다."""
    board, got = run("all", when, cases=("a", "b"))
    assert board.stops == 1 and got == "중지"
    assert board.fps == ORIGINAL and board.reboots == 2


def test_stop_before_any_change_leaves_the_board_alone(run):
    board, got = run("case", "원본을 저장하는 중")
    assert board.stops == 1 and got == "중지"
    assert board.fps == ORIGINAL and board.reboots == 0


def test_stop_reports_a_restore_that_failed(run, monkeypatch):
    def broken(*_a):
        raise RuntimeError("디스크 오류")

    monkeypatch.setattr(setup.SetupManager, "run_teardown", broken)
    board, got = run("case", "보드가 꺼진 동안")
    assert board.stops == 1 and got == pim_check.EXIT_RECOVERY_UNVERIFIED
