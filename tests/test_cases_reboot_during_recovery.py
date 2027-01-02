"""fault_reboot_during_recovery: 카메라 복구 도중 재부팅한 뒤 카메라와 녹화가 돌아오는지 보는 케이스.

보드 명령을 임시 폴더와 가짜 프로세스·시계를 상대로 실제 셸에서 돌린다. 진짜 프로세스는 죽이지 않고
재부팅도 하지 않는다. 복구 기록의 값은 pim-package-jhw#193 을 보드에서 재현한 기록에서 옮겼다.
"""
from __future__ import annotations

import json
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

import setup as setup_mod
from checks.base_check import BaseCheck
from config import load_profile
from engine import Engine
from plan import execute_plan, load_plan, resolve_cases
from setup import SetupManager, readiness_kwargs
from ssh import SshClient

ROOT = Path(__file__).resolve().parents[1] / "profiles"
CASE = "fault_reboot_during_recovery"
PROFILE = load_profile(str(ROOT), case=CASE)
REBOOT = PROFILE["setup"]["reboot_command"]
WATCH = PROFILE["setup"]["inject_command"]
INTERRUPTED, RETURNED = PROFILE["checks"]["custom_commands"]
ID = "c0a26a35-f030-443d-9f78-25adbe2f5fa1"
ANCHOR = "root/shared_v/pim_recovery_reboot"
RECOVERY = "var/lib/pim-camera/recovery"
ACTIVE = "run/pim-camera/recovery/active.json"

# sleep 한 번이 한 걸음이다. due/<걸음>/ 의 파일은 그 걸음에 나타나고 빈 파일은 지워진 것이다.
PRELUDE = r"""
FAKE='%s'; N=0
tick() {
  d="$FAKE/due/$N"; [ -d "$d" ] && { cp -r "$d/." "$FAKE/"; rm -r "$d"; }
  N=$((N + 1))
}
sleep() {
  case "$1" in *.*) ;; *) read -r u _ < "$FAKE/proc/uptime"; echo "$((${u%%.*} + $1)).00 1.00" > "$FAKE/proc/uptime" ;; esac
  tick
}
pgrep() { [ "$*" = "-x gstApp" ] && [ -s "$FAKE/pid" ] && cat "$FAKE/pid"; }
pkill() { echo "pkill $*" >> "$FAKE/done"; : > "$FAKE/pid"; }
systemctl() { echo "systemctl $*" >> "$FAKE/done"; }
sync() { [ -s "$1" ]; }
tick
"""


class Board:
    def __init__(self, root, *, enabled=(0, 1, 2, 3)):
        self.root = root
        for name in ("due", "tmp/cam_state", "proc/sys/kernel/random", f"{RECOVERY}/history",
                     "run/pim-camera/recovery", "opt/pim/bin", "root/shared_v", "dev/shm"):
            (root / name).mkdir(parents=True, exist_ok=True)
        self.put("proc/sys/kernel/random/boot_id", "boot-a")
        self.put("proc/uptime", "100.00 1.00")
        self.put("pid", "")
        channel = [{"enable": ch in enabled} for ch in range(4)]
        self.put("root/shared_v/edgeconf_pim.json", json.dumps({"VHL_CAM": {
            "i2c2": {"ch0": channel[0], "ch1": channel[1]}, "i2c1": {"ch2": channel[2], "ch3": channel[3]}}}))

    def put(self, path, value, at=None):
        target = self.root / path if at is None else self.root / "due" / str(at) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        text = value if isinstance(value, str) else json.dumps(value)
        target.write_text(f"{text}\n" if text else "")

    def record(self, channels=(0, 1, 2, 3), *, pid="1107", ext="mp4", size=200_000):
        """gstApp 이 채널마다 쓰는 중인 파일을 연 상태."""
        self.put("pid", pid)
        folder = self.root / "proc" / pid / "fd"
        folder.mkdir(parents=True, exist_ok=True)
        for ch in channels:
            part = self.root / f"dev/shm/OHT1_20261020_193100-ch{ch}.{ext}.part"
            part.write_bytes(b"x" * size)
            (folder / str(20 + ch)).symlink_to(part)

    def state(self, status, *, request=ID, at=None):
        self.put(f"{RECOVERY}/state.json", {"actions": {"gstapp_restart": {
            "last_request_id": request, "last_status": status}}}, at=at)

    def active(self, status, at=None):
        self.put(ACTIVE, {"id": ID, "status": status} if status else "", at=at)

    def request(self, *, exit_code=0, starts=None):
        """복구 명령. starts 를 주면 그 PID 로 gstApp 을 띄운다."""
        tool = self.root / "opt/pim/bin/cam-recoveryctl"
        tool.write_text(f"#!/bin/sh\necho \"ctl $*\" >> '{self.root}/done'\n"
                        + (f"echo {starts} > '{self.root}/pid'\n" if starts else "")
                        + f"[ {exit_code} = 0 ] && echo {ID}\nexit {exit_code}\n")
        tool.chmod(0o755)

    def done(self):
        path = self.root / "done"
        return [line.split(" --")[0] for line in path.read_text().splitlines()] if path.exists() else []

    def uptime(self):
        return int((self.root / "proc/uptime").read_text().split(".")[0])

    def shell(self, command, shell="/bin/sh"):
        command = re.sub(r"(?<![\w.])/(?=(?:tmp/|var/|run/|proc/|root/|opt/))", f"{self.root}/", command)
        result = subprocess.run([shell, "-c", PRELUDE % self.root + command + "\ntrue"],
                                capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def judge(self, spec, **kwargs):
        output = self.shell(spec["command"], **kwargs)
        return bool(re.search(spec["expected_regex"], output)), output


# --- 복구 도중 재부팅 ---

def _recording(root, **kwargs):
    """녹화 중인 보드. 재시작은 세 걸음 뒤에 끝나고 요청은 확인 단계에 들어간다."""
    board = Board(root, **kwargs)
    board.record()
    board.request()
    board.state("SUCCEEDED", request="older")
    board.active("RUNNING", at=1)
    board.state("RUNNING", at=1)
    board.state("SUCCEEDED", at=3)
    board.active("VERIFYING", at=3)
    return board


@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
@pytest.mark.parametrize("active", ["RUNNING", "VERIFYING"])
def test_board_is_rebooted_after_the_restart_and_before_the_request_ends(tmp_path, shell, active):
    board = _recording(tmp_path)
    board.active(active, at=3)
    assert board.shell(REBOOT, shell=shell) == ""
    assert board.done() == ["ctl request gstapp_restart", "pkill -9 -x gstApp", "systemctl reboot"]
    assert (tmp_path / ANCHOR).read_text() == f"{ID} boot-a\n"


@pytest.mark.parametrize("change,shown", [
    (lambda b: b.put("pid", ""), "gstApp not found"),
    (lambda b: (b.root / "proc/1107/fd/22").unlink(), "ch2 was not being recorded"),
    (lambda b: b.put("root/shared_v/edgeconf_pim.json", "{"), "no enabled channel"),
    (lambda b: b.request(exit_code=75), "recovery request refused, exit 75"),
    (lambda b: (b.root / "opt/pim/bin/cam-recoveryctl").unlink(), "recovery request refused, exit 127"),
    (lambda b: b.state("FAILED", at=3), "gstApp restart did not succeed (FAILED)"),
    (lambda b: b.active("", at=3), "recovery ended before the reboot (not active)"),
    (lambda b: b.active("SUCCEEDED", at=3), "recovery ended before the reboot (SUCCEEDED)"),
    (lambda b: (b.root / ANCHOR).mkdir(), "cannot write"),
])
def test_board_is_not_rebooted_when_no_recovery_is_running(tmp_path, change, shown):
    board = _recording(tmp_path)
    change(board)
    answer = board.shell(REBOOT)
    assert answer.startswith("NOT_REBOOTED ") and shown in answer
    assert "systemctl reboot" not in board.done()
    assert not (tmp_path / ANCHOR).is_file()


def test_restart_that_never_ends_is_given_up(tmp_path):
    board = _recording(tmp_path)
    board.state("RUNNING", at=3)
    assert board.shell(REBOOT) == "NOT_REBOOTED gstApp restart did not succeed (RUNNING)"
    assert board.done() == ["ctl request gstapp_restart"]


def test_an_older_restart_is_not_taken_for_this_one(tmp_path):
    board = _recording(tmp_path)
    for step in (1, 3):
        (tmp_path / f"due/{step}/{RECOVERY}/state.json").unlink()
    assert board.shell(REBOOT) == "NOT_REBOOTED gstApp restart did not succeed (no record)"


def test_disabled_channel_need_not_record(tmp_path):
    board = _recording(tmp_path, enabled=(0, 3))
    for ch in (1, 2):
        (tmp_path / f"proc/1107/fd/{20 + ch}").unlink()
    assert board.shell(REBOOT) == "" and "systemctl reboot" in board.done()


def test_old_record_does_not_outlive_a_refused_attempt(tmp_path):
    board = _recording(tmp_path)
    board.put(ANCHOR, "older boot-0")
    board.request(exit_code=69)
    board.shell(REBOOT)
    assert board.judge(INTERRUPTED) == (False, "FAIL no reboot record")


# --- 정말 복구 도중이었는가 ---

def _rebooted(root, *, action="SUCCEEDED", status="FAILED", interrupted=True, request=ID):
    board = Board(root)
    board.put(ANCHOR, f"{ID} boot-a")
    board.put("proc/sys/kernel/random/boot_id", "boot-b")
    board.state(action, request=request)
    record = {"status": status, "rc": 70, "interrupted": interrupted, "interrupted_reason": "owner_stale"}
    if interrupted is None:
        del record["interrupted"]
    board.put(f"{RECOVERY}/history/{ID}.json", {"request": record})
    return board


@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
def test_record_of_the_reproduced_defect_counts_as_interrupted(tmp_path, shell):
    assert _rebooted(tmp_path).judge(INTERRUPTED, shell=shell) == (
        True, "OK restart SUCCEEDED, request FAILED interrupted=true")


@pytest.mark.parametrize("change,shown", [
    ({"status": "SUCCEEDED", "interrupted": None}, "request SUCCEEDED interrupted=false"),
    ({"status": "FAILED", "interrupted": None}, "request FAILED interrupted=false"),
    ({"action": "RUNNING"}, "restart RUNNING"),
    ({"request": "other"}, "replaced by another restart"),
])
def test_recovery_that_was_not_cut_off_fails(tmp_path, change, shown):
    passed, output = _rebooted(tmp_path, **change).judge(INTERRUPTED)
    assert not passed and shown in output, output


@pytest.mark.parametrize("missing,shown", [(f"{RECOVERY}/history/{ID}.json", "no request record"),
                                           (f"{RECOVERY}/state.json", "no record"),
                                           (ANCHOR, "no reboot record")])
def test_missing_record_fails(tmp_path, missing, shown):
    board = _rebooted(tmp_path)
    (tmp_path / missing).unlink()
    passed, output = board.judge(INTERRUPTED)
    assert not passed and output.startswith("FAIL") and shown in output


def test_board_that_did_not_reboot_fails(tmp_path):
    board = _rebooted(tmp_path)
    board.put("proc/sys/kernel/random/boot_id", "boot-a")
    assert board.judge(INTERRUPTED) == (False, "FAIL the board did not reboot")


# --- 5분 안에 돌아왔는가 ---

def _returned(root, *, uptime=100, state="healthy", **kwargs):
    board = Board(root)
    board.put(ANCHOR, f"{ID} boot-a")
    board.put("proc/sys/kernel/random/boot_id", "boot-b")
    board.put("proc/uptime", f"{uptime}.50 1.00")
    board.put("tmp/cam_state/state", state)
    board.record(**kwargs)
    return board


def _watch(board, **kwargs):
    """점검 전에 기다려 적은 기록을 점검이 읽는다."""
    assert board.shell(WATCH, **kwargs) == ""
    return board.judge(RETURNED, **kwargs)


@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
@pytest.mark.parametrize("ext", ["mp4", "ts"])
def test_healthy_board_passes_at_once(tmp_path, shell, ext):
    assert _watch(_returned(tmp_path, ext=ext), shell=shell) == (True, "OK 100s after boot")


@pytest.mark.parametrize("uptime,passed", [(300, True), (301, False)])
def test_five_minutes_is_the_limit(tmp_path, uptime, passed):
    got, output = _watch(_returned(tmp_path, uptime=uptime))
    assert got is passed, output
    assert passed or output == "FAIL 301s after boot: recording, but not seen within 300s"


def test_board_that_comes_back_later_is_waited_for(tmp_path):
    board = _returned(tmp_path, state="degraded")
    board.put("tmp/cam_state/state", "healthy", at=20)
    assert _watch(board) == (True, "OK 200s after boot")


@pytest.mark.parametrize("kwargs,shown", [
    ({"state": "degraded"}, "cam_state=degraded;"), ({"state": ""}, "cam_state=none;"),
    ({"channels": (0, 1, 3)}, " ch2 not recording;"), ({"size": 2_000}, " ch0 not recording;"),
    ({"pid": ""}, " ch3 not recording;"),
])
def test_board_that_does_not_come_back_fails_after_five_minutes(tmp_path, kwargs, shown):
    if kwargs.get("pid") == "":
        board = _returned(tmp_path)
        board.put("pid", "")
    else:
        board = _returned(tmp_path, **kwargs)
    passed, output = _watch(board)
    assert not passed and output.startswith("FAIL 305s after boot:") and shown in output, output
    assert 300 < board.uptime() < SshClient("h", "u", "p").command_timeout


def test_only_enabled_channels_are_expected(tmp_path):
    board = _returned(tmp_path, channels=(0, 3))
    Board(tmp_path, enabled=(0, 3))
    board.put("pid", "1107")
    passed, output = _watch(board)
    assert passed, output


def test_unreadable_settings_fail(tmp_path):
    board = _returned(tmp_path)
    board.put("root/shared_v/edgeconf_pim.json", "{")
    assert _watch(board) == (False, "FAIL no enabled channel")


@pytest.mark.parametrize("seen,passed", [(280, True), (301, False)])
def test_first_result_of_the_boot_is_kept(tmp_path, seen, passed):
    """점검을 다시 하거나 접속이 끊겨 명령을 다시 보내도 처음 적은 결과로 판정한다."""
    board = _returned(tmp_path, uptime=seen)
    first = _watch(board)
    assert first[0] is passed
    board.put("proc/uptime", "340.00 1.00")
    assert board.judge(RETURNED) == first
    assert _watch(board) == first


def test_result_of_another_boot_is_not_used(tmp_path):
    board = _returned(tmp_path)
    _watch(board)
    board.put("proc/sys/kernel/random/boot_id", "boot-c")
    assert board.judge(RETURNED) == (False, "FAIL no record of this boot")


def test_watch_ends_when_the_record_is_removed(tmp_path):
    """중지한 뒤 정리가 기록을 지우면 보드에 남은 명령도 끝나고, 기록을 다시 만들지 않는다."""
    board = _returned(tmp_path, state="degraded")
    board.put(ANCHOR, "", at=3)
    board.put("tmp/cam_state/state", "healthy", at=9)
    assert _watch(board) == (False, "FAIL no record of this boot")
    assert (tmp_path / ANCHOR).read_text() == "" and board.uptime() < 150


# --- 케이스와 plan ---

class Clock:
    """setup 의 시계. 기다리면 바로 그만큼 지난다."""

    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, sec):
        self.now += sec

    def __getattr__(self, name):
        return getattr(time, name)


class Ssh:
    """가짜 보드에 붙은 접속. systemctl reboot 을 받으면 새 부팅이 된다."""

    def __init__(self, board, after_boot):
        self.board, self.after_boot = board, after_boot

    def run(self, command, **_kwargs):
        output = self.board.shell(command)
        if "systemctl reboot" in self.board.done() and self.after_boot:
            self.after_boot, boot = None, self.after_boot
            boot(self.board)
        return output

    def check_connectivity(self, *_args, **_kwargs):
        return True

    def close(self):
        pass


def _run_plan(board, monkeypatch, after_boot=None, others=()):
    def engine(ssh, profile):
        made = Engine(ssh, profile)
        made.checks = [*others, *(c for c in made.checks if c.name == "custom_commands")]
        return made

    monkeypatch.setattr("time.sleep", lambda sec: board.put("proc/uptime", f"{board.uptime() + int(sec)}.00 1.00"))
    monkeypatch.setattr(setup_mod, "time", Clock())
    monkeypatch.setattr(SetupManager, "_stabilize", lambda _self, _sec: None)
    plan = load_plan(str(ROOT / "plans/fault_injection.yaml"))
    plan.cases = {"regression": [CASE]}
    plan.execution["wait_between_cases"] = 0
    [done] = execute_plan(plan, str(ROOT), ssh_factory=lambda *_a: Ssh(board, after_boot),
                          setup_factory=SetupManager, engine_factory=engine)
    return done


def _comes_back(channels=(0, 1, 2, 3)):
    def boot(board):
        board.put("proc/sys/kernel/random/boot_id", "66666666-7777-8888-9999-aaaaaaaaaaaa")
        board.put(f"{RECOVERY}/history/{ID}.json", {"request": {"status": "FAILED", "interrupted": True}})
        board.put("tmp/cam_state/state", "healthy")
        for old in (board.root / "proc/1107/fd").iterdir():
            old.unlink()
        board.record(channels, pid="900")
    return boot


@pytest.mark.parametrize("channels,passed", [((0, 1, 2, 3), True), ((0, 1, 2), False)])
def test_plan_reboots_once_and_judges_the_new_boot(tmp_path, monkeypatch, channels, passed):
    board = _recording(tmp_path)
    board.put("proc/sys/kernel/random/boot_id", "11111111-2222-3333-4444-555555555555")
    done = _run_plan(board, monkeypatch, _comes_back(channels))
    assert done.passed is passed, done
    assert done.error is None and done.retries_used == 0
    assert board.done().count("systemctl reboot") == 1
    assert not (tmp_path / ANCHOR).exists()


def test_board_back_in_time_passes_even_when_the_checks_are_run_again(tmp_path, monkeypatch):
    class Late(BaseCheck):
        """처음 한 번은 아직 준비되지 않은 점검. 60초 뒤 모든 점검을 다시 한다."""

        name = "late"
        answers = ["gstApp is not running", ""]

        def collect(self, _ssh, _profile):
            return {"reason": self.answers.pop(0)}

        def validate(self, data, _profile):
            return not data["reason"], data["reason"] or "OK"

    def boot(board):
        _comes_back()(board)
        board.put("proc/uptime", "280.00 1.00")

    board = _recording(tmp_path)
    board.put("proc/sys/kernel/random/boot_id", "11111111-2222-3333-4444-555555555555")
    done = _run_plan(board, monkeypatch, boot, others=[Late()])
    assert board.uptime() > 300 and not Late.answers
    assert done.passed, done


def test_plan_reports_why_the_board_was_not_rebooted(tmp_path, monkeypatch):
    board = _recording(tmp_path)
    board.request(exit_code=75)
    done = _run_plan(board, monkeypatch)
    assert not done.passed and done.retries_used == 0
    assert done.error == "SETUP_EXCEPTION: RuntimeError: NOT_REBOOTED recovery request refused, exit 75"
    assert "systemctl reboot" not in board.done()


def test_plan_brings_gstapp_back_when_the_reboot_was_given_up_after_the_kill(tmp_path, monkeypatch):
    board = _recording(tmp_path)
    board.active("", at=3)
    board.request(starts=1300)
    done = _run_plan(board, monkeypatch)
    assert done.error.startswith("SETUP_EXCEPTION: RuntimeError: NOT_REBOOTED recovery ended before the reboot")
    assert board.done() == ["ctl request gstapp_restart", "pkill -9 -x gstApp", "ctl request gstapp_restart"]
    assert (tmp_path / "pid").read_text() == "1300\n"


def test_gstapp_is_killed_right_after_this_case():
    names = [name for _section, name in resolve_cases(load_plan(str(ROOT / "plans/fault_injection.yaml")), str(ROOT))]
    at = names.index(CASE)
    assert names[at:at + 2] == [CASE, "fault_gstapp_recording"]
    plans = [p.stem for p in (ROOT / "plans").glob("*.yaml") if CASE in str(yaml.safe_load(p.read_text())["cases"])]
    assert plans == ["fault_injection"]


def test_camera_is_waited_for_after_the_reboot():
    assert readiness_kwargs(PROFILE)["ready_camera_init"] is True
    assert PROFILE["setup"]["single_injection"] is True
    assert PROFILE["setup"]["stabilize_sec"] < 300 - 60  # 부팅하고 접속될 때까지를 더해도 5분 안에 판정을 시작한다


@pytest.mark.parametrize("up_after,asked", [(0, 0), (1, 1), (4, 4)])
def test_cleanup_waits_for_gstapp_and_then_clears_the_record(tmp_path, up_after, asked):
    board = Board(tmp_path)
    board.request(exit_code=75)
    board.put(ANCHOR, f"{ID} boot-a")
    board.put("pid", "1200", at=up_after)
    board.shell(PROFILE["teardown"]["recovery_command"])
    assert len(board.done()) == asked
    assert board.shell(PROFILE["teardown"]["recovery_verify_command"]) == "OK"
    assert not (tmp_path / ANCHOR).exists()


def test_cleanup_reports_a_dead_gstapp(tmp_path):
    board = Board(tmp_path)
    board.request(exit_code=75)
    board.put(ANCHOR, f"{ID} boot-a")
    board.shell(PROFILE["teardown"]["recovery_command"])
    assert len(board.done()) == 12
    assert board.shell(PROFILE["teardown"]["recovery_verify_command"]) == "FAIL"
    assert (tmp_path / ANCHOR).exists()


# --- setup.reboot_command ---

class RebootSsh:
    def __init__(self, answer: str | Exception = ""):
        self.answer, self.commands, self.boot = answer, [], "11111111-2222-3333-4444-555555555555"

    def run(self, command, **_kwargs):
        self.commands.append(command)
        if command == "go down":
            if isinstance(self.answer, Exception):
                self.boot = "66666666-7777-8888-9999-aaaaaaaaaaaa"
                raise self.answer
            return self.answer
        return self.boot if setup_mod.BOOT_ID_PATH in command else ""

    def check_connectivity(self, **_kwargs):
        return True


def test_reboot_command_reboots_without_touching_the_settings(monkeypatch):
    monkeypatch.setattr(setup_mod, "time", Clock())
    ssh = RebootSsh(ConnectionError("gone"))
    manager = SetupManager(ssh)
    waited = []
    monkeypatch.setattr(manager, "_stabilize", waited.append)
    assert manager.run_setup({"reboot_command": "go down", "stabilize_sec": 77, "inject_command": "then this"}) is True
    assert waited == [77]
    assert ssh.commands.index("go down") < ssh.commands.index("then this")
    assert not [c for c in ssh.commands if "edgeconf" in c or "ord_vcm" in c]
    assert manager.changed_snapshots() == {}


def test_reboot_command_that_gave_up_is_not_waited_for(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _sec: pytest.fail("waited"))
    with pytest.raises(RuntimeError, match="^NOT_REBOOTED busy$"):
        SetupManager(RebootSsh("NOT_REBOOTED busy")).run_setup({"reboot_command": "go down", "inject_command": "no"})


class StoppedSsh(RebootSsh):
    """재부팅 명령이 도는 동안 중지 신호를 받는 접속."""

    def run(self, command, **kwargs):
        if command == "go down":
            signal.raise_signal(signal.SIGINT)
        return super().run(command, **kwargs)


def test_stop_before_the_reboot_does_not_wait_for_one(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _sec: pytest.fail("waited"))
    ssh, handler = StoppedSsh("NOT_REBOOTED busy"), signal.getsignal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt):
        SetupManager(ssh).run_setup({"reboot_command": "go down", "inject_command": "no"})
    assert ssh.commands[-1] == "go down" and signal.getsignal(signal.SIGINT) is handler


def test_stop_at_the_reboot_waits_for_the_new_boot(monkeypatch):
    monkeypatch.setattr(setup_mod, "time", Clock())
    ssh = StoppedSsh(ConnectionError("gone"))
    with pytest.raises(KeyboardInterrupt):
        SetupManager(ssh).run_setup({"reboot_command": "go down", "stabilize_sec": 0, "inject_command": "no"})
    assert ssh.commands[-2] == "go down" and setup_mod.BOOT_ID_PATH in ssh.commands[-1]


def test_reboot_command_works_outside_the_main_thread(monkeypatch):
    """여러 보드를 함께 시험할 때는 작업 스레드에서 돈다. 거기서는 신호 처리기를 바꿀 수 없다."""
    monkeypatch.setattr(setup_mod, "time", Clock())
    done = []
    thread = threading.Thread(target=lambda: done.append(SetupManager(RebootSsh(ConnectionError("gone"))).run_setup(
        {"reboot_command": "go down", "stabilize_sec": 0})))
    thread.start()
    thread.join(60)
    assert done == [True]


@pytest.mark.parametrize("key", ["edgeconf_changes", "ord_vcm_changes"])
def test_reboot_command_with_setting_changes_is_refused(monkeypatch, key):
    monkeypatch.setattr(setup_mod, "time", Clock())
    ssh = RebootSsh()
    with pytest.raises(ValueError, match="reboot_command"):
        SetupManager(ssh).run_setup({"reboot_command": "go down", key: {".a": 1}, "reboot_after": True})
    assert ssh.commands == []
