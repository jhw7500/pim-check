"""boot_frames 점검과 reboot_repeat plan: 같은 설정으로 되풀이해 재부팅하며 채널별 첫 프레임을 본다.

보드 명령은 임시 폴더를 상대로 실제 셸에서 돌린다. 재부팅은 하지 않는다. 스냅샷의 형식은
test_checks_frame_flow.py 의 2026-10-19 보드 실측을 따른다.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from fnmatch import fnmatch
from pathlib import Path

import pytest

import setup as setup_mod
from checks import boot_frames, checks_for_scope
from checks.base_check import BaseCheck
from checks.boot_frames import BootFramesCheck
from config import load_profile
from engine import Engine
from plan import evaluate_gate, execute_plan, list_plans, load_plan, render_reports, resolve_cases
from setup import SetupManager
from ssh import SshConnectionError
from tests.test_checks_frame_flow import REAL_FIRST, _snap
from verify_retry import is_stabilization_reason

ROOT = Path(__file__).resolve().parents[1] / "profiles"
PLAN = ROOT / "plans/reboot_repeat.yaml"
CASE = "reboot_same_config"
PROFILE = load_profile(str(ROOT), case=CASE)
REBOOT = PROFILE["setup"]["reboot_command"]
RECORD = "root/shared_v/pim_boot_frames"
STATE = "var/lib/pim-camera/recovery/state.json"
SNAPSHOT = "run/pim-camera/gstApp.json"
KERN = "var/log/cantops/kern.log"
CONFIG = {"boot_frames": {"enabled": True, "limit_sec": 120},
          "frame_flow": {"path": "/run/pim-camera/gstApp.json"}}
ALL = {"ch0": 300, "ch1": 300, "ch2": 300, "ch3": 300}

STUBS = """
systemctl() { echo "systemctl $*" >> '%s/done'; }
sync() { [ -s "$1" ] && echo "sync ${1##*/}" >> '%s/done'; }
"""


class Clock:
    """점검의 시계. 기다리면 그만큼 지나고, 그때 일어날 일이 있으면 일어난다."""

    def __init__(self, board=None, events=()):
        self.now, self.board, self.events = 0.0, board, list(events)

    def monotonic(self):
        return self.now

    def sleep(self, sec):
        self.now += sec
        if self.board:
            self.board.uptime(self.board.up + sec)
        while self.events and self.events[0][0] <= self.now:
            self.events.pop(0)[1]()

    def __getattr__(self, name):
        return getattr(time, name)


class Board:
    """가짜 보드이면서 거기에 붙은 접속."""

    def __init__(self, root, *, enabled=(0, 1, 2, 3), fps=15):
        self.root, self.up, self.commands = root, 0, []
        for name in ("root/shared_v", "proc/sys/kernel/random", "var/lib/pim-camera/recovery"):
            (root / name).mkdir(parents=True, exist_ok=True)
        channel = [{"enable": ch in enabled} for ch in range(4)]
        self.put("root/shared_v/edgeconf_pim.json", json.dumps({"VHL_CAM": {
            "fps": fps, "i2c2": {"ch0": channel[0], "ch1": channel[1]},
            "i2c1": {"ch2": channel[2], "ch3": channel[3]}}}))
        self.put("proc/sys/kernel/random/boot_id", "00000000-7777-8888-9999-aaaaaaaaaaaa")
        self.uptime(60)
        self.recoveries(3, 1)
        self.put(RECORD, "4")
        self.frames(ALL, at=60)

    def put(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{text}\n")

    def uptime(self, sec):
        self.up = sec
        self.put("proc/uptime", f"{sec:.2f} 1.00")

    def recoveries(self, *attempted):
        self.put(STATE, json.dumps({"actions": {f"action{n}": {"attempted": count}
                                                for n, count in enumerate(attempted)}}))

    def frames(self, counters, *, at):
        self.put(SNAPSHOT, _snap(counters, t_ms=int(at * 1000)))

    def done(self):
        path = self.root / "done"
        return path.read_text().splitlines() if path.exists() else []

    def run(self, command, **_kwargs):
        self.commands.append(command)
        command = re.sub(r"(?<![\w.])/(?=(?:var/|run/|proc/|root/))", f"{self.root}/", command)
        result = subprocess.run(["/bin/sh", "-c", STUBS % (self.root, self.root) + command], capture_output=True,
                                text=True, timeout=30)
        return result.stdout if result.returncode == 0 else None

    def check_connectivity(self, *_args, **_kwargs):
        return True

    def close(self):
        pass


class Other(BaseCheck):
    """boot_frames 와 함께 도는 다른 점검. failing() 이 참인 동안 실패한다."""
    name = "other"

    def __init__(self, failing):
        self.failing = failing

    def collect(self, _ssh, _config):
        return {}

    def validate(self, _data, _config):
        return (False, "broken") if self.failing() else (True, "")


def _check(board, monkeypatch, *events, config=CONFIG, others=()):
    monkeypatch.setattr(boot_frames, "time", Clock(board if isinstance(board, Board) else None, events))
    monkeypatch.setattr("engine.time", Clock())
    engine = Engine(board, {"checks": config})
    engine.checks = [BootFramesCheck(), *others]
    result = engine.run_snapshot()[0]
    return result["passed"], result["reason"], result["data"]


# --- 점검 ---

def test_runs_only_where_it_is_enabled():
    """켜지 않은 시험의 결과 목록은 이 점검이 생기기 전과 같다."""
    def names(config):
        return [c.name for c in Engine(None, {"checks": config}).checks]

    assert "boot_frames" in [c.name for c in checks_for_scope("snapshot")]
    assert "boot_frames" in names(CONFIG)
    others = [name for name in names(CONFIG) if name != "boot_frames"]
    assert names({}) == names({"boot_frames": None}) == names({"boot_frames": {"enabled": False}}) == others


def test_first_frame_time_of_each_channel_is_recorded(tmp_path, monkeypatch):
    board = Board(tmp_path)
    board.frames({"ch0": 300, "ch1": 285, "ch2": 300, "ch3": 150}, at=60)
    passed, reason, data = _check(board, monkeypatch)
    assert passed, reason
    assert data["first_frame_sec"] == {"ch0": 40.0, "ch1": 41.0, "ch2": 40.0, "ch3": 50.0}
    assert "ch0 40.0s" in reason and "ch3 50.0s" in reason
    assert len(board.commands) == 1 and "kern_log" not in data


def test_time_of_the_real_board_sample(tmp_path, monkeypatch):
    """2026-10-19 보드: 부팅 2239초 뒤 15fps 로 33058 프레임."""
    board = Board(tmp_path, enabled=(0,))
    board.put(SNAPSHOT, REAL_FIRST)
    board.uptime(2239)
    passed, reason, data = _check(board, monkeypatch)
    assert passed, reason
    assert data["first_frame_sec"] == {"ch0": 35.1}


def test_disabled_channel_is_not_expected(tmp_path, monkeypatch):
    board = Board(tmp_path, enabled=(0, 2))
    board.frames({"ch0": 300, "ch2": 300}, at=60)
    passed, reason, data = _check(board, monkeypatch)
    assert passed, reason
    assert list(data["first_frame_sec"]) == ["ch0", "ch2"]


def test_channel_that_starts_later_is_waited_for(tmp_path, monkeypatch):
    board = Board(tmp_path)
    board.frames({**ALL, "ch1": 0}, at=60)
    passed, reason, data = _check(board, monkeypatch, (30, lambda: board.frames({**ALL, "ch1": 15}, at=90)))
    assert passed, reason
    assert data["first_frame_sec"]["ch1"] == 89.0


def _klog(*lines):
    return "\n".join(f"2026-10-26 08:53:01.001 kernel[notice][{at:12.6f}] {text}" for at, text in lines)


@pytest.mark.parametrize("counters", [{"ch0": 300, "ch1": 300, "ch2": 300, "ch3": 0}, {"ch0": 300, "ch1": 300, "ch2": 300}])
def test_channel_without_frames_fails_and_keeps_the_kernel_log(tmp_path, monkeypatch, counters):
    """jhw7500/pim-package-jhw#223: 기동 중 CSI 하나가 꺼진 보드."""
    board = Board(tmp_path)
    board.frames(counters, at=60)
    board.put(KERN, _klog((41.5, "old boot"), (0, "Linux version 5.15"), (30.2, "csi timeout")))
    passed, reason, data = _check(board, monkeypatch)
    assert not passed
    assert "ch3 no frames" in reason and "ch0 40.0s" in reason
    assert not is_stabilization_reason(reason)
    assert data["first_frame_sec"]["ch3"] is None
    assert data["kern_log"].strip() == _klog((0, "Linux version 5.15"), (30.2, "csi timeout"))
    assert 120 < board.up <= 130


@pytest.mark.parametrize("frames,passed", [(900, True), (885, False)])
def test_first_frame_after_the_limit_fails(tmp_path, monkeypatch, frames, passed):
    board = Board(tmp_path)
    board.uptime(180)
    board.frames({**ALL, "ch0": 1800, "ch1": 1800, "ch2": 1800, "ch3": frames}, at=180)
    ok, reason, data = _check(board, monkeypatch)
    assert ok is passed, reason
    assert ("kern_log" in data) is not passed


@pytest.mark.parametrize("broken", [True, False])
def test_kernel_log_is_kept_when_only_another_check_fails(tmp_path, monkeypatch, broken):
    board = Board(tmp_path)
    board.put(KERN, _klog((0, "Linux version 5.15"), (70.1, "later fault")))
    passed, reason, data = _check(board, monkeypatch, others=[Other(lambda: broken)])
    assert passed, reason
    assert data["first_frame_sec"]["ch0"] == 40.0
    assert data.get("kern_log") == (
        _klog((0, "Linux version 5.15"), (70.1, "later fault")) + "\n" if broken else None)


def test_kernel_log_starts_at_the_last_boot_and_keeps_the_end(tmp_path):
    """이 파일에는 notice 이상만 들어와 'Booting Linux' 줄이 없다. 커널 시각이 0 으로 돌아간 곳이 새 부팅이다."""
    board = Board(tmp_path)
    boot = [(0, "Linux version 5.15"), (24.0015, "one"), (24.001499, "two, a moment earlier"), (90, "last")]
    board.put(KERN, _klog((0, "Linux version 5.15"), (33.1, "old fault"), *boot))
    assert board.run(boot_frames.KERN_LOG_COMMAND).strip() == _klog(*boot)
    board.put(KERN, _klog((0, "Linux version 5.15"), (90, "early"), *((100 + n, f"line {n}") for n in range(3000))))
    kept = board.run(boot_frames.KERN_LOG_COMMAND).strip().splitlines()
    assert len(kept) == 3000 and kept[0].endswith("line 0") and kept[-1].endswith("line 2999")


@pytest.mark.parametrize("back", [True, False])
def test_kernel_log_is_tried_when_the_check_lost_the_board(tmp_path, monkeypatch, back):
    class Dropping(Board):
        def run(self, command, **kwargs):
            if command != boot_frames.KERN_LOG_COMMAND or not back:
                raise SshConnectionError("down")
            return super().run(command, **kwargs)

    passed, reason, data = _check(Dropping(tmp_path), monkeypatch)
    assert not passed and "SSH_ERROR" in reason
    assert ("kern_log" in data) is back


def test_late_start_still_fails_when_it_is_read_again(tmp_path, monkeypatch):
    """다른 점검 때문에 1분 뒤 다시 읽어도 늦게 뜬 부팅이 통과로 바뀌지 않는다."""
    board = Board(tmp_path)
    board.frames({**ALL, "ch3": 0}, at=60)
    assert not _check(board, monkeypatch)[0]
    board.uptime(200)
    board.frames({"ch0": 2400, "ch1": 2400, "ch2": 2400, "ch3": 600}, at=200)
    passed, reason, _data = _check(board, monkeypatch)
    assert not passed and "ch3 160.0s" in reason


@pytest.mark.parametrize("attempted", [(4, 1), (3, 2), (0, 0)])
def test_boot_that_needed_a_recovery_fails(tmp_path, monkeypatch, attempted):
    """제품이 스스로 되살린 부팅도 첫 기동은 실패한 것이다."""
    board = Board(tmp_path)
    board.recoveries(*attempted)
    passed, reason, data = _check(board, monkeypatch)
    assert not passed and f"recovery count 4 -> {sum(attempted)}" in reason
    assert "kern_log" in data


def test_missing_recovery_state_counts_as_none(tmp_path, monkeypatch):
    board = Board(tmp_path)
    (tmp_path / STATE).unlink()
    board.put(RECORD, "0")
    assert _check(board, monkeypatch)[0]


def test_boot_without_a_record_fails(tmp_path, monkeypatch):
    board = Board(tmp_path)
    (tmp_path / RECORD).unlink()
    passed, reason, _data = _check(board, monkeypatch)
    assert not passed and "no reboot record" in reason


@pytest.mark.parametrize("text", ["{", '{"VHL_CAM": {}}'])
def test_unreadable_settings_fail(tmp_path, monkeypatch, text):
    board = Board(tmp_path)
    board.put("root/shared_v/edgeconf_pim.json", text)
    passed, reason, _data = _check(board, monkeypatch)
    assert not passed and "no enabled channel" in reason


def test_settings_without_an_enabled_channel_fail(tmp_path, monkeypatch):
    passed, reason, _data = _check(Board(tmp_path, enabled=()), monkeypatch)
    assert not passed and "no enabled channel" in reason


@pytest.mark.parametrize("snapshot", [None, "{"])
def test_missing_or_broken_snapshot_fails(tmp_path, monkeypatch, snapshot):
    board = Board(tmp_path)
    (tmp_path / SNAPSHOT).unlink() if snapshot is None else board.put(SNAPSHOT, snapshot)
    passed, reason, _data = _check(board, monkeypatch)
    assert not passed and "ch0 no frames" in reason


def test_board_that_cannot_be_read_fails(monkeypatch):
    class Dead:
        def run(self, _command, **_kwargs):
            return None
    passed, reason, data = _check(Dead(), monkeypatch)
    assert not passed and reason == "could not read the board"
    assert data["kern_log"] is None


def test_long_kernel_log_keeps_the_last_lines(tmp_path):
    board = Board(tmp_path)
    board.put(KERN, "\n".join(f"line {n}" for n in range(5000)))
    kept = board.run(boot_frames.KERN_LOG_COMMAND).splitlines()
    assert (kept[0], kept[-1], len(kept)) == ("line 2000", "line 4999", 3000)


# --- 케이스 ---

def test_board_is_rebooted_after_the_recovery_count_is_recorded(tmp_path):
    board = Board(tmp_path)
    board.recoveries(3, 0, 5)
    assert board.run(REBOOT) == ""
    assert (tmp_path / RECORD).read_text() == "8\n"
    assert board.done() == ["sync pim_boot_frames", "systemctl reboot"]


def test_board_without_recoveries_records_zero(tmp_path):
    board = Board(tmp_path)
    (tmp_path / STATE).unlink()
    assert board.run(REBOOT) == ""
    assert (tmp_path / RECORD).read_text() == "0\n"


def test_board_is_not_rebooted_when_the_count_cannot_be_recorded(tmp_path):
    board = Board(tmp_path)
    (tmp_path / RECORD).unlink()
    (tmp_path / RECORD).mkdir()
    assert board.run(REBOOT).startswith("NOT_REBOOTED ") and board.done() == []


def test_case_reads_the_count_the_way_the_check_does():
    assert boot_frames.RECOVERY_COUNT in REBOOT and f"/{RECORD}" in REBOOT
    assert boot_frames.RECORD == f"/{RECORD}"


def test_case_does_not_change_the_settings():
    setup = PROFILE["setup"]
    assert not setup.get("edgeconf_changes") and not setup.get("ord_vcm_changes")
    assert setup["single_injection"] is True and setup["camera_init_required"] is True
    assert PROFILE["checks"]["boot_frames"]["enabled"] is True
    assert PROFILE["checks"]["frame_flow"]["enabled"] is True


def test_cleanup_removes_the_record(tmp_path):
    board = Board(tmp_path)
    board.run(PROFILE["teardown"]["recovery_command"])
    assert not (tmp_path / RECORD).exists()
    assert board.run(PROFILE["teardown"]["recovery_verify_command"]).strip() == "OK"


# --- plan ---

def test_plan_reboots_thirty_times_and_is_only_run_on_its_own():
    plan = load_plan(str(PLAN))
    assert plan.execution["repeat"] == 30 and plan.execution["case_retry"] == 0
    assert plan.execution["stop_on_fail"] is False
    assert plan.gate["threshold_pass_rate"] == 1.0 and plan.gate["allow_known_issue"] is False
    repeated = []
    for name in list_plans(str(ROOT)):
        other = load_plan(str(ROOT / f"plans/{name}.yaml"))
        selectors = other.cases.get("regression", []) + other.cases.get("delta", [])
        assert name == "reboot_repeat" or not any(fnmatch(CASE, selector) for selector in selectors)
        if other.execution["repeat"] != 1:
            repeated.append(name)
    assert repeated == ["reboot_repeat"] and resolve_cases(plan, str(ROOT)) == [("regression", CASE)]


def _run_plan(board, monkeypatch, boots, repeat, lost=None, other=None):
    """boots[n] 은 n 번째 재부팅 뒤의 보드를 만든다. lost 번째 재부팅에서는 돌아오지 않는다.
    other 번째 재부팅에서는 다른 점검만 실패한다."""
    class Ssh:
        rebooted = 0

        def run(self, command, **kwargs):
            if Ssh.rebooted == lost:
                return None
            output = board.run(command, **kwargs)
            if board.done().count("systemctl reboot") > Ssh.rebooted:
                Ssh.rebooted += 1
                board.put("proc/sys/kernel/random/boot_id", f"0000000{Ssh.rebooted}-7777-8888-9999-aaaaaaaaaaaa")
                board.uptime(60)
                board.frames(ALL, at=60)
                boots.get(Ssh.rebooted, lambda: None)()
            return output

        def check_connectivity(self, *_args, **_kwargs):
            return Ssh.rebooted != lost

        close = board.close

    def engine(ssh, profile):
        made = Engine(ssh, profile)
        made.checks = [c for c in made.checks if c.name == "boot_frames"]
        made.checks.append(Other(lambda: Ssh.rebooted == other))
        return made

    monkeypatch.setattr("time.sleep", lambda _sec: None)
    monkeypatch.setattr(setup_mod, "time", Clock())
    monkeypatch.setattr(boot_frames, "time", Clock(board))
    monkeypatch.setattr(SetupManager, "_stabilize", lambda _self, _sec: None)
    plan = load_plan(str(PLAN))
    plan.execution["repeat"] = repeat
    done = execute_plan(plan, str(ROOT), ssh_factory=lambda *_a: Ssh(), setup_factory=SetupManager,
                        engine_factory=engine)
    return plan, done, evaluate_gate(plan, done)


def test_every_boot_is_judged_and_reported(tmp_path, monkeypatch):
    board = Board(tmp_path / "board")
    plan, done, gate = _run_plan(board, monkeypatch, {}, 3)
    assert [d.case_name for d in done] == [f"{CASE} ({n}/3)" for n in (1, 2, 3)]
    assert all(d.passed for d in done) and gate.verdict == "PASS", done
    assert board.done().count("systemctl reboot") == 3
    assert not (board.root / RECORD).exists()


def test_one_failed_boot_fails_the_plan_and_the_rest_still_run(tmp_path, monkeypatch):
    """jhw7500/max9296#143: 30번 중 한 번 카메라가 함께 실패하는 보드."""
    board = Board(tmp_path / "board")

    def second():
        board.frames({"ch0": 300, "ch1": 300, "ch2": 0, "ch3": 0}, at=60)
        board.put(KERN, _klog((0, "Linux version 5.15"), (12.5, "firmware transfer stalled")))

    plan, done, gate = _run_plan(board, monkeypatch, {2: second}, 4)
    assert [d.passed for d in done] == [True, False, True, True]
    assert gate.verdict == "FAIL"
    for report in plan.reports:
        report["path"] = str(tmp_path / f"out.{report['format']}")
    render_reports(plan, done, gate, host="192.0.2.1", base_path=str(tmp_path))
    saved = json.loads((tmp_path / "out.json").read_text())["executions"]
    failed = saved[1]["results"][0]
    assert failed["data"]["first_frame_sec"] == {"ch0": 40.0, "ch1": 40.0, "ch2": None, "ch3": None}
    assert "firmware transfer stalled" in failed["data"]["kern_log"]
    assert all("kern_log" not in run["results"][0]["data"] for run in saved if run["passed"])
    assert f"{CASE} (2/4)" in (tmp_path / "out.markdown_summary").read_text()


def test_boot_that_fails_on_another_check_keeps_its_own_kernel_log(tmp_path, monkeypatch):
    board = Board(tmp_path / "board")
    # 로그는 재부팅을 넘어 이어진다
    lines = [(0, "Linux version 5.15"), (40.25, "boot 1"), (0, "Linux version 5.15"), (39.5, "boot 2"),
             (0, "Linux version 5.15"), (41.0, "boot 3")]
    boots = {n: lambda n=n: board.put(KERN, _klog(*lines[:2 * n])) for n in (1, 2, 3)}
    _plan, done, gate = _run_plan(board, monkeypatch, boots, 3, other=2)
    assert [d.passed for d in done] == [True, False, True] and gate.verdict == "FAIL"
    assert [r["passed"] for r in done[1].results] == [True, False]
    assert [d.results[0]["data"].get("kern_log") for d in done] == [
        None, _klog((0, "Linux version 5.15"), (39.5, "boot 2")) + "\n", None]


def test_board_that_does_not_come_back_stops_the_plan(tmp_path, monkeypatch):
    board = Board(tmp_path / "board")
    _plan, done, gate = _run_plan(board, monkeypatch, {}, 30, lost=2)
    assert [d.passed for d in done[:2]] == [True, False] and "SETUP_TIMEOUT" in done[1].error, done
    assert board.done().count("systemctl reboot") == 2
    assert all(d.section == "cleanup" for d in done[2:]) and gate.verdict == "FAIL"
