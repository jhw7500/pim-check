"""읽기 전용 plan(smoke_safe, smoke_4ch_gate, recording_continuity, long_watch)이 보드를 바꾸지 않는지와 판정이 맞는지 본다."""
from __future__ import annotations

import copy
import json
import pathlib
import re
import subprocess

import pytest

import verify_retry
from checks.frame_flow import frame_flow_command
from checks.frame_watch import watch_command
from config import load_profile
from engine import Engine
from plan import execute_plan, load_plan, resolve_cases
from run_control import READ_ONLY_PLANS

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROFILES = str(ROOT / "profiles")
READ_ONLY = {"smoke_safe": ["board_hw_observe_only", "config_integrity"],
             "smoke_4ch_gate": ["config_integrity", "qa_4ch_readonly_gate"],
             "recording_continuity": ["recording_observe_only"],
             "long_watch": ["frame_observe_only"]}

# 읽기만 하는 프로그램. 여기에 없는 프로그램은 모두 쓰기로 본다.
_READER = re.compile(
    r"(cat|echo|printf|test|\[|jq|stat|ls|df|head|tail|grep|tr|wc|awk|find|ps|pgrep|sleep|true|modinfo|dpkg-query"
    r"|mountpoint|ss -tlnp|ip addr show|journalctl (--no-pager|-t)|date \+\S+|systemctl is-active|cut|nice -n 19 ffprobe)(\s|$)")
_WRITE_OPTION = re.compile(
    r"\s-(delete|exec|execdir|ok|okdir|fprint0?|fprintf|fls)\b|\s--(vacuum|rotate|flush)|\bsystem\s*\(|\bprint[^;}]*[>|]")
_SHELL_WORD = re.compile(r"(if|then|else|elif|do|while|until|!|\{)\s+|\w+=\S*\s*")


def test_dashboard_skips_the_question_only_for_the_plans_checked_here():
    # 연속 녹화 확인과 12시간 감시는 읽기 전용이지만 보드를 오래 잡으므로 시작하기 전에 묻는다
    assert READ_ONLY_PLANS == set(READ_ONLY) - {"recording_continuity", "long_watch"}


def writes(command: str) -> bool:
    """아는 읽기 명령만으로 된 것이 아니면 True. 작은따옴표 안의 `>` 는 jq·awk 의 비교다."""
    if "`" in command or _WRITE_OPTION.search(command):
        return True
    text = re.sub(r"'[^']*'", "''", command).replace("\\(", "").replace("\\)", "")
    text = re.sub(r"\d?>\s*/dev/null|\d>&\d", "", text)
    if ">" in text:
        return True
    for part in re.split(r"&&|\|\||\$\(|[;|&()\n]", text):
        part = part.strip()
        while word := _SHELL_WORD.match(part):
            part = part[word.end():]
        if part.strip('"') and part not in ("fi", "done", "}") and not part.startswith("for ") \
                and not _READER.match(part):
            return True
    return False


class RecordingBoard:
    """받은 명령을 모두 적고 늘 같은 값을 돌려준다."""

    def __init__(self):
        self.commands = []

    def check_connectivity(self, *_args, **_kwargs):
        return True

    def run(self, command, *_args, **_kwargs):
        self.commands.append(command)
        return "1"

    def close(self):
        pass


def _commands_sent(plan, monkeypatch) -> list[str]:
    board = RecordingBoard()
    monkeypatch.setattr(verify_retry.time, "sleep", lambda _s: None)

    def no_setup(_ssh):
        raise AssertionError("읽기 전용 plan 이 설정 변경·재부팅 담당(SetupManager)을 만들었다")

    done = execute_plan(plan, PROFILES, ssh_factory=lambda *_a: board, setup_factory=no_setup,
                        engine_factory=Engine)
    assert [e.case_name for e in done] == [name for _, name in resolve_cases(plan, PROFILES)]
    assert all(e.results and not e.error for e in done), [(e.case_name, e.error) for e in done]
    for execution in done:
        checks = load_profile(PROFILES, case=execution.case_name)["checks"]
        # 항목이 없는 케이스는 12시간 감시(frame_observe_only)다
        wanted = ([i["command"] for i in checks.get("custom_commands") or []]
                  or [watch_command(checks["frame_flow"]["path"])])
        assert set(wanted) <= set(board.commands)
    return board.commands


@pytest.mark.parametrize("command, expected", [
    ("touch /mnt/sd_cam/.t 2>/dev/null && rm -f /mnt/sd_cam/.t", True),
    ("echo 1 > /sys/class/leds/x/brightness", True),
    ("jq '.a = 1' /root/a.json > /tmp/a.json", True),
    ("systemctl restart cam-operate.service", True),
    ("pkill -9 gstApp", True),
    ("sh -c 'echo 1 > /sys/class/leds/x/brightness'", True),
    ("sed -E -i s/a/b/ /root/a.json", True),
    ("sed --in-place s/a/b/ /root/a.json", True),
    ("find /tmp -name '*.log' -delete", True),
    ("U=$(rm -f /tmp/a); echo \"$U\"", True),
    ("if test -e /tmp/a; then date -s 12:00; fi", True),
    ("awk '{print > \"/tmp/a\"}' /tmp/b", True),
    ("some-new-tool --check", True),
    ("jq -r '[.a] | all(. > 0)' /root/a.json 2>/dev/null", False),
    ("mountpoint -q /mnt/sd_cam 2>/dev/null && echo MOUNTED || echo NOT_MOUNTED", False),
    ("systemctl is-active cam-operate.service 2>&1", False),
    ("for m in a b; do echo \"$m=$(cat /sys/module/$m/srcversion 2>/dev/null)\"; done", False),
    ("cat /tmp/a 2>/dev/null || { sleep 1; cat /tmp/a; }", False),
])
def test_write_detector(command, expected):
    assert writes(command) is expected


@pytest.mark.parametrize("name", READ_ONLY)
def test_plan_only_reads_the_board(name, monkeypatch):
    plan = load_plan(f"{PROFILES}/plans/{name}.yaml")
    assert [case for _, case in resolve_cases(plan, PROFILES)] == READ_ONLY[name]
    assert [c for c in _commands_sent(plan, monkeypatch) if writes(c)] == []


def test_same_run_finds_the_write_in_the_full_board_check(monkeypatch):
    """대조군: 쓰기 항목이 있는 board_hw_check 는 같은 방법으로 걸린다."""
    plan = copy.deepcopy(load_plan(f"{PROFILES}/plans/smoke_safe.yaml"))
    plan.cases["regression"] = ["board_hw_check"]
    found = [c for c in _commands_sent(plan, monkeypatch) if writes(c)]
    assert len(found) == 1 and found[0].startswith("touch /mnt/sd_cam/")


def test_observe_only_is_the_board_check_without_the_sd_write():
    """board_hw_check 를 고치면 읽기 전용 사본도 함께 고쳐야 한다."""
    full = load_profile(PROFILES, case="board_hw_check")
    seen = load_profile(PROFILES, case="board_hw_observe_only")
    items = full["checks"]["custom_commands"]
    full["checks"]["custom_commands"] = [i for i in items if i["name"] != "CAM SD 쓰기 가능"]
    assert len(full["checks"]["custom_commands"]) == len(items) - 1
    assert seen["checks"] == full["checks"] and seen["monitor"] == full["monitor"]
    assert "setup" not in seen and "teardown" not in seen


# --- 4채널 판정 ---

def _edgeconf() -> dict:
    def channel():
        return {"enable": True, "led_flash": {"enable": False}, "bps": [8192, 4096]}
    return {"VHL_CAM": {"cam_width": 1280, "cam_height": 720, "fps": 30,
                        "i2c2": {"ch0": channel(), "ch1": channel()},
                        "i2c1": {"ch2": channel(), "ch3": channel()}}}


def _failed(conf: dict, tmp_path) -> list[str]:
    path = tmp_path / "edgeconf_pim.json"
    path.write_text(json.dumps(conf))
    failed = []
    for item in load_profile(PROFILES, case="qa_4ch_readonly_gate")["checks"]["custom_commands"]:
        command = item["command"].replace("/root/shared_v/edgeconf_pim.json", str(path))
        out = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=10)
        if out.returncode or out.stdout.strip() != item["expected"]:
            failed.append(item["name"])
    return failed


def test_four_channel_gate_accepts_a_four_channel_board(tmp_path):
    assert _failed(_edgeconf(), tmp_path) == []


@pytest.mark.parametrize("bus, channel, key, value, expected", [
    ("i2c2", "ch0", "enable", False, ["CH0 활성 상태"]),
    ("i2c2", "ch1", "enable", None, ["CH1 활성 상태"]),
    ("i2c2", "ch1", "enable", "true", ["CH1 활성 상태"]),
    ("i2c1", "ch2", "enable", False, ["CH2 활성 상태"]),
    ("i2c1", "ch3", "enable", False, ["CH3 활성 상태"]),
    ("i2c1", "ch3", "led_flash", {"enable": True}, ["4채널 LED 모두 OFF"]),
    ("i2c2", "ch0", "led_flash", {}, ["4채널 LED 모두 OFF"]),
    ("i2c1", "ch2", "bps", [0, 4096], ["4채널 녹화 bps[0] 이 양수"]),
    ("i2c1", "ch2", "bps", ["8192"], ["4채널 녹화 bps[0] 이 양수"]),
    ("i2c1", "ch2", "bps", "[8192]", ["4채널 녹화 bps[0] 이 양수"]),
    ("i2c1", "ch2", "bps", None, ["4채널 녹화 bps[0] 이 양수"]),
])
def test_four_channel_gate_names_the_wrong_channel_setting(bus, channel, key, value, expected, tmp_path):
    conf = _edgeconf()
    conf["VHL_CAM"][bus][channel][key] = value
    assert _failed(conf, tmp_path) == expected


@pytest.mark.parametrize("key, value", [("cam_width", None), ("cam_height", 0), ("fps", "30")])
def test_four_channel_gate_rejects_bad_camera_settings(key, value, tmp_path):
    conf = _edgeconf()
    conf["VHL_CAM"][key] = value
    assert _failed(conf, tmp_path) == ["해상도와 fps 가 양수"]


class RunningBoard(RecordingBoard):
    """설정 파일은 4채널이고 gstApp 은 앞에서부터 running 개 채널만 돌리는 보드."""

    def __init__(self, flow_command, running):
        super().__init__()
        self.flow_command, self.running = flow_command, running

    def _snapshot(self, second):
        channels = [{"block": "gstreamer", "scope": {"kind": "channel", "id": f"ch{n}"},
                     "status": "OK" if n < self.running else "N/A", "code": "OK" if n < self.running else "DISABLED",
                     "evidence": [{"name": "enc_queue_input", "value": 30 * second}] if n < self.running else []}
                    for n in range(4)]
        return json.dumps({"pid": 1, "boot_id": "b", "sequence": second, "observed_monotonic_ms": 1000 * second,
                           "observations": channels})

    def run(self, command, *args, **kwargs):
        if command == self.flow_command:
            return f"A={self._snapshot(1)}\nB={self._snapshot(4)}\nE=[30,true,true,true,true]\n"
        return super().run(command, *args, **kwargs)


@pytest.mark.parametrize("running, passed", [(4, True), (2, False)])
def test_four_channel_gate_compares_the_settings_with_the_running_channels(running, passed):
    """설정만 4채널로 바꾸고 재시작하지 않은 보드는 통과하지 못한다."""
    profile = load_profile(PROFILES, case="qa_4ch_readonly_gate")
    flow = profile["checks"]["frame_flow"]
    board = RunningBoard(frame_flow_command(flow["path"], flow["sample_sec"]), running)
    result = {r["name"]: r for r in Engine(board, profile).run_snapshot()}["frame_flow"]
    assert result["passed"] is passed, result["reason"]
    assert ("ch2 enabled in edgeconf but gstApp reports DISABLED" in result["reason"]) is not passed
