"""커널 로그로 판정하는 항목은 로그 근거가 없으면 통과하면 안 된다 (pim-check#211).

`grep … | wc -l` 과 `awk … END{print n+0}` 은 빈 입력에서도 0 을 낸다. 기대값도 0 이라
로그가 없거나 멈춘 보드가 '오류 없음' 으로 통과했다. 케이스 YAML 의 실제 명령을 셸에서
돌리고 `checks/custom.py` 로 판정한다. 보드·SSH 는 쓰지 않는다.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

import pytest
import yaml

from checks.custom import CustomCommandCheck

CASES_DIR = pathlib.Path(__file__).resolve().parent.parent / "profiles" / "cases"
KERN_LOG = "/var/log/cantops/kern.log"
BOOT = "2026-10-26 08:53:00"
BOOT_ID = "5c1762b0-374c-4b2d-adfb-b8b5419b0d80"
INJECTED_AT = "40.00\n"

# 각 항목이 찾아야 하는 오류. 커널 로그로 판정하는 케이스를 새로 만들면 여기에 추가한다.
ERROR_TEXT = {
    "board_error_detect.yaml": "[max9296.c:1456] ch0 MCP4018(0x2f) write fail",
    "fault_cam_disconnect.yaml": "[max9296.c:1001] ch0 Error i2c write reg",
    "fault_gstapp_zombie.yaml": "gstApp[1181]: segfault at 0 ip 0000ffff",
    "fault_high_cpu.yaml": "Out of memory: Killed process 1181 (gstApp)",
    "fault_i2c_bus_error.yaml": "i2c i2c-2: transfer timeout",
    "fault_memory_leak.yaml": "oom-kill:constraint=CONSTRAINT_NONE",
    "fault_rtc_fail.yaml": "rtc-pcf8563 0-0051: read error",
    "fault_sd_recovery.yaml": "EXT4-fs error (device mmcblk1p1)",
    "fault_sd_unmounted.yaml": "Kernel panic - not syncing",
    "fault_system_hang.yaml": "watchdog: BUG: soft lockup - CPU#1 stuck",
    "verify_sd_missing.yaml": "Kernel panic - not syncing",
}
# 부팅 뒤 경과 시간으로 범위를 정한다. 나머지는 벽시계(세션 앵커 또는 부팅 시각)를 쓴다.
MONOTONIC = {"fault_rtc_fail.yaml", "fault_sd_unmounted.yaml"}


def _judged_items():
    items = {}
    for path in sorted(CASES_DIR.glob("*.yaml")):
        profile = yaml.safe_load(path.read_text()) or {}
        for item in (profile.get("checks") or {}).get("custom_commands") or []:
            if KERN_LOG in item.get("command", "") and any(k.startswith("expected") for k in item):
                assert path.name not in items, f"{path.name}: 커널 로그 판정 항목이 둘 이상이다"
                items[path.name] = item
    return items


ITEMS = _judged_items()
every_case = pytest.mark.parametrize("case", sorted(ERROR_TEXT))
clock_case = pytest.mark.parametrize("case", sorted(set(ERROR_TEXT) - MONOTONIC))


def _line(clock: str, uptime: float, text: str, level: str = "emerg") -> str:
    return f"2026-10-26 {clock}.001 kernel[{level}][{uptime:12.6f}] {text}\n"


BOOTED = _line("08:53:01", 1.0, "Booting Linux", "notice")
RUNNING = _line("08:53:50", 50.0, "streaming OK", "notice")
CLEAN = BOOTED + RUNNING


def _judge(tmp_path, case, source, *, uptime=BOOT, anchor=None, injected_at=INJECTED_AT):
    """명령을 돌려 (출력, 통과 여부, 실패 사유)를 돌려준다. source 가 None 이면 로그가 없다."""
    files = {name: tmp_path / name for name in ("kern.log", "anchor", "boot_id", "injected_at")}
    files["boot_id"].write_text(BOOT_ID + "\n")
    for name, content in (("kern.log", source), ("anchor", anchor), ("injected_at", injected_at)):
        if content is not None:
            files[name].write_text(content)
    item = ITEMS[case]
    command = (item["command"].replace(KERN_LOG, str(files["kern.log"]))
               .replace("/tmp/pim_check_anchor", str(files["anchor"]))
               .replace("/tmp/pim_inject_anchor", str(files["injected_at"]))
               .replace("/proc/sys/kernel/random/boot_id", str(files["boot_id"]))
               .replace("uptime -s", f"printf '%s\\n' '{uptime}'"))
    r = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=8)
    output = r.stdout.strip()
    # ssh.run 은 exit≠0 을 None 으로 바꾼다. 근거가 없다는 사실도 출력으로 전해야 한다.
    assert r.returncode == 0 and output and "\n" not in output, (r.returncode, r.stdout, r.stderr)
    row = {"name": item["name"], "command": item["command"], "output": output,
           "on_fail": item.get("on_fail"),
           **{k: item.get(k) for k in ("expected", "expected_min", "expected_max", "expected_regex")}}
    ok, reason = CustomCommandCheck().validate({"results": [row], "skipped": False}, {})
    return output, ok, reason


def test_every_judged_kernel_log_item_is_covered():
    assert set(ITEMS) == set(ERROR_TEXT)


@every_case
@pytest.mark.parametrize("source", [None, ""], ids=["missing", "empty"])
def test_missing_or_empty_log_fails(tmp_path, case, source):
    output, ok, reason = _judge(tmp_path, case, source)
    assert (output, ok) == ("NO_SOURCE", False)
    assert "NO_SOURCE" in reason


@every_case
def test_log_that_exists_but_cannot_be_read_fails(tmp_path, case):
    # 디렉터리는 -s 검사를 통과하지만 읽을 수 없다. chmod 와 달리 root 로 돌려도 재현된다.
    (tmp_path / "kern.log").mkdir()
    assert _judge(tmp_path, case, None)[1] is False


@every_case
def test_log_without_kernel_stamps_fails(tmp_path, case):
    assert _judge(tmp_path, case, "no stamp on this line\n")[1] is False


@clock_case
def test_log_that_stopped_before_this_boot_fails(tmp_path, case):
    """경과 시간만 쓰는 MONOTONIC 두 항목은 부팅을 구분할 수 없어 빠진다."""
    stopped = _line("08:40:00", 1.0, "Booting Linux", "notice")
    assert _judge(tmp_path, case, stopped)[:2] == ("NO_LINES_THIS_BOOT", False)


@every_case
def test_clean_log_passes(tmp_path, case):
    assert _judge(tmp_path, case, CLEAN)[:2] == ("0", True)


@every_case
def test_the_error_it_looks_for_fails(tmp_path, case):
    output, ok, _ = _judge(tmp_path, case, CLEAN + _line("08:54:00", 60.0, ERROR_TEXT[case]))
    assert re.match(r"(COUNT=)?1\b", output), output
    assert ok is False


@every_case
def test_error_from_an_earlier_boot_is_not_counted(tmp_path, case):
    earlier = _line("08:40:00", 900.0, ERROR_TEXT[case])
    assert _judge(tmp_path, case, earlier + CLEAN)[:2] == ("0", True)


@clock_case
def test_error_before_the_session_started_is_not_counted(tmp_path, case):
    source = CLEAN + _line("08:54:00", 60.0, ERROR_TEXT[case])
    anchor = f"2026-10-26 08:55:00\n{BOOT_ID}\n"
    assert _judge(tmp_path, case, source, anchor=anchor)[:2] == ("0", True)


@clock_case
@pytest.mark.parametrize("times", [
    {"uptime": ""}, {"uptime": "bad-time"}, {"anchor": f"bad-time\n{BOOT_ID}\n"},
    {"anchor": f"2099-01-01 00:00:00\n{BOOT_ID}\n"},
], ids=["no-uptime", "bad-uptime", "bad-anchor", "future-anchor"])
def test_start_time_that_cannot_be_trusted_fails(tmp_path, case, times):
    assert _judge(tmp_path, case, CLEAN, **times)[:2] == ("INVALID_START_TIME", False)


@pytest.mark.parametrize("injected_at", [None, "", "\n", "unknown\n"],
                         ids=["missing", "empty", "blank", "not-a-number"])
def test_unmount_check_fails_without_the_injection_time(tmp_path, injected_at):
    output, ok, _ = _judge(tmp_path, "fault_sd_unmounted.yaml", CLEAN, injected_at=injected_at)
    assert (output, ok) == ("NO_INJECT_TIME", False)


def test_unmount_check_ignores_errors_before_the_injection(tmp_path):
    case = "fault_sd_unmounted.yaml"
    before = BOOTED + _line("08:53:30", 30.0, ERROR_TEXT[case]) + RUNNING
    assert _judge(tmp_path, case, before)[:2] == ("0", True)


def test_clock_scoped_checks_differ_only_in_their_pattern():
    """근거 확인을 여덟 파일에 복사해 쓰므로, 한 곳만 바뀌면 여기서 드러난다."""
    commands = {re.sub(r"grep -aiE '[^']+'", "grep -aiE PATTERN", ITEMS[case]["command"])
                for case in set(ERROR_TEXT) - MONOTONIC - {"board_error_detect.yaml"}}
    assert len(commands) == 1
