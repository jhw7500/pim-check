"""board_error_detect kernel error accounting: explicit origin and fail-closed evidence.

These cases feed a boot-time MCP4018 failure pattern to the actual YAML
shell command. No board, SSH, reboot or SD files.
"""
from __future__ import annotations

import pathlib
import subprocess
import tempfile

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROFILE = ROOT / "profiles" / "cases" / "board_error_detect.yaml"
LOG_PATH = "/var/log/cantops/kern.log"
ANCHOR_PATH = "/tmp/pim_check_anchor"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
BOOT_TIME = "2026-10-26 08:53:00"
BOOT_ID = "5c1762b0-374c-4b2d-adfb-b8b5419b0d80"

ERRORS = [
    "2026-10-26 08:53:27.381 kernel[err][   27.251533] [I2C:2][max9296.c:1456] ch0 MCP4018(0x2f) write fail: wiper=0x10 ret=-6",
    "2026-10-26 08:53:27.633 kernel[err][   27.251891] [I2C:2][max9296.c:3468] ch0 single applied fail (ret=-6)",
    "2026-10-26 08:53:28.245 kernel[err][   28.115421] [I2C:2][max9296.c:1456] ch0 MCP4018(0x2f) write fail: wiper=0x10 ret=-6",
    "2026-10-26 08:53:29.245 kernel[err][   28.115791] [I2C:2][max9296.c:3468] ch0 single applied fail (ret=-6)",
]
NOISE = (
    "2026-10-26 08:53:26.001 kernel[err][    1.100000] "
    "imx8-pcie-phy failed to get clock"
)


# 보드 실측(pim-mp 1.0.0.20, 2026-12-26 UTC): 끊긴 조각을 다시 보내 적재에 성공한 부팅의 줄.
# 줄 머리의 날짜와 시각은 위 BOOT_TIME 뒤가 되게 바꿨다.
RESENDS = [
    "2026-10-26 08:53:30.965 kernel[warning][   30.246383] max9296 1-0048: "
    "firmware load: chunk at byte 50930 failed (-6), resend 1/5, 1/20 in this load",
    "2026-10-26 08:53:30.965 kernel[warning][   30.246387] max9296 2-0048: "
    "firmware load: chunk at byte 50930 failed (-6), resend 1/5, 1/20 in this load",
]
# 적재가 끝내 실패하면 드라이버가 따로 남기는 줄. 문구는 보드 실측이고 줄 머리는 시험용이다.
LOAD_FAILED = ("2026-10-26 08:53:31.100 kernel[err][   30.380000] max9296 1-0048: "
               "firmware load i2c failure: -6")


def _spec(*, gating: bool = True):
    profile = yaml.safe_load(PROFILE.read_text())
    rows = [row for row in profile["checks"]["custom_commands"]
            if LOG_PATH in row["command"] and ("expected" in row) is gating]
    assert len(rows) == 1, "커널 에러 계수 체크와 진단 항목을 하나씩 유지해야 한다"
    return rows[0]


def _run(source: str | None, *, anchor: str | None = None,
         uptime: str = BOOT_TIME, boot_id: str = BOOT_ID, gating: bool = True):
    with tempfile.TemporaryDirectory() as d:
        directory = pathlib.Path(d)
        log = directory / "kern.log"
        aid = directory / "anchor"
        bid = directory / "boot_id"
        bid.write_text(boot_id + "\n")
        if source is not None:
            log.write_text(source)
        if anchor is not None:
            aid.write_text(anchor)
        command = (_spec(gating=gating)["command"]
                   .replace(LOG_PATH, str(log))
                   .replace(ANCHOR_PATH, str(aid))
                   .replace(BOOT_ID_PATH, str(bid))
                   .replace("uptime -s",
                            "printf '%s\\n' '" + uptime + "'"))
        return subprocess.run(["sh", "-c", command],
                              capture_output=True, text=True, timeout=8)


def test_boot_fallback_annotates_real_failure_and_does_not_suppress_it():
    r = _run("\n".join([NOISE, *ERRORS]) + "\n")
    assert r.returncode == 0, r.stderr
    output = r.stdout.strip()
    assert output == ("COUNT=4 SCOPE=BOOT_FALLBACK START=" + BOOT_TIME
                      + " FIRST_AT=2026-10-26 08:53:27 LAST_AT=2026-10-26 08:53:29")


def test_diagnostic_item_shows_first_and_last_error_lines():
    r = _run("\n".join([NOISE, *ERRORS]) + "\n", gating=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "FIRST=" + ERRORS[0][:180] + " LAST=" + ERRORS[-1][:180]
    assert _run(NOISE + "\n", gating=False).stdout.strip() == "NONE"


def test_recovered_firmware_resend_is_not_an_error():
    source = "\n".join([NOISE, *RESENDS]) + "\n"
    r = _run(source)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "0"
    assert _run(source, gating=False).stdout.strip() == "NONE"


def test_firmware_load_that_failed_after_resends_is_still_counted():
    source = "\n".join([*RESENDS, LOAD_FAILED]) + "\n"
    assert _run(source).stdout.strip() == (
        "COUNT=1 SCOPE=BOOT_FALLBACK START=" + BOOT_TIME
        + " FIRST_AT=2026-10-26 08:53:31 LAST_AT=2026-10-26 08:53:31")
    assert _run(source, gating=False).stdout.strip() == (
        "FIRST=" + LOAD_FAILED[:180] + " LAST=" + LOAD_FAILED[:180])


@pytest.mark.parametrize("text", [
    "max9296 1-0048: firmware load: chunk at byte 50930 failed (-6)",
    "[I2C:1][max9296.c:5141] firmware write i2c failure",
    "[I2C:1][max9296.c:5065] AP1302 boot check failed: channel 1 stage pre_download addr 0x3c",
    "max9296 1-0048: firmware load: chunk at byte 1 failed (-6), resend 1/5, 1/20 in this load; "
    "i2c error",
])
def test_only_the_exact_resend_line_is_excluded(text):
    line = "2026-10-26 08:53:30.965 kernel[err][   30.246383] " + text
    assert _run(line + "\n").stdout.strip().startswith("COUNT=1 ")


def test_current_boot_session_anchor_scopes_only_after_anchor():
    r = _run("\n".join(ERRORS) + "\n",
             anchor="2026-10-26 08:53:28\n" + BOOT_ID + "\n")
    assert r.returncode == 0
    assert r.stdout.startswith("COUNT=1 SCOPE=SESSION START=2026-10-26 08:53:28")


@pytest.mark.parametrize("anchor", [
    "2026-10-26 08:52:59", BOOT_TIME, "2026-10-26 08:53:01"])
def test_reboot_path_anchor_is_labelled_boot_not_session(anchor):
    """setup.py _write_session_anchor 는 재부팅 경로에서 `uptime -s` 를 앵커로 쓴다."""
    r = _run("\n".join(ERRORS) + "\n", anchor=anchor + "\n" + BOOT_ID + "\n")
    assert r.returncode == 0
    assert r.stdout.startswith(f"COUNT=4 SCOPE=BOOT START={anchor} FIRST_AT=")


def test_wrong_boot_anchor_is_explicit_boot_fallback():
    r = _run("\n".join(ERRORS) + "\n",
             anchor="2026-10-26 08:53:28\nother-boot-id\n")
    assert r.returncode == 0
    assert "COUNT=4 SCOPE=BOOT_FALLBACK" in r.stdout


def test_no_matching_errors_is_exact_zero():
    r = _run(NOISE + "\n2026-10-26 08:53:29.001 kernel[notice] streaming OK\n")
    assert r.returncode == 0
    assert r.stdout.strip() == "0"


def test_missing_or_empty_kernel_log_fails_closed():
    for source in (None, ""):
        r = _run(source)
        assert r.returncode == 0
        assert r.stdout.strip() == "NO_SOURCE"


def test_log_without_current_boot_lines_fails_closed():
    old = "2026-10-26 08:40:00.001 kernel[err] max9296.c:1456 write fail\n"
    undated = "write fail without a timestamp\n"
    for source in (old, undated, old + undated):
        for anchor in (None, "2026-10-26 08:54:00\n" + BOOT_ID + "\n"):
            r = _run(source, anchor=anchor)
            assert r.returncode == 0
            assert r.stdout.strip() == "NO_LINES_THIS_BOOT"


def test_undated_error_line_is_counted_without_quoting_it():
    r = _run(ERRORS[0] + "\nrecovering after write fail\n")
    assert r.returncode == 0
    assert r.stdout.strip().endswith("FIRST_AT=2026-10-26 08:53:27 LAST_AT=UNDATED")
    assert r.stdout.startswith("COUNT=2 ")


def test_quiet_session_after_boot_lines_is_exact_zero():
    r = _run("\n".join(ERRORS) + "\n",
             anchor="2026-10-26 08:54:00\n" + BOOT_ID + "\n")
    assert r.returncode == 0
    assert r.stdout.strip() == "0"


def test_future_start_time_fails_closed():
    r = _run("\n".join(ERRORS) + "\n",
             anchor="2099-01-01 00:00:00\n" + BOOT_ID + "\n")
    assert r.returncode == 0
    assert r.stdout.strip() == "INVALID_START_TIME"


def test_invalid_boot_wall_clock_fails_closed():
    for uptime in ("", "2026/10/26 08:53:00", "bad-time"):
        r = _run("\n".join(ERRORS) + "\n", uptime=uptime)
        assert r.returncode == 0
        assert r.stdout.strip() == "INVALID_START_TIME"


def test_all_errors_counted_but_sample_is_bounded():
    huge = ("2026-10-26 08:53:29.001 kernel[err] max9296.c:1456 write fail "
            + "x" * 3000)
    r = _run("\n".join([huge] * 100) + "\n")
    assert r.returncode == 0
    assert r.stdout.startswith("COUNT=100 SCOPE=BOOT_FALLBACK")
    assert len(_run("\n".join([huge] * 100) + "\n", gating=False).stdout) < 600


@pytest.mark.parametrize("text", [
    "pim_cam: link recovering after i2c fail", "gstApp is not running: write fail"])
def test_log_text_cannot_turn_a_real_error_into_not_ready_yet(text):
    """로그 문구가 실패 사유에 섞이면 verify_retry 가 '준비 중'으로 분류한다."""
    from checks.custom import CustomCommandCheck
    from engine import _is_pinnable
    from verify_retry import is_stabilization_reason

    source = "2026-10-26 08:53:29.001 kernel[err] " + text + "\n"
    results = [
        {"name": s["name"], "command": s["command"], "output": _run(source, gating=g).stdout,
         "expected": s.get("expected"), "expected_min": None, "expected_max": None,
         "expected_regex": None, "on_fail": s["on_fail"]}
        for g, s in ((True, _spec()), (False, _spec(gating=False)))]
    assert text in results[1]["output"]
    assert text not in results[0]["output"]
    ok, reason = CustomCommandCheck().validate({"results": results, "skipped": False}, {})
    assert ok is False
    assert "COUNT=1" in reason
    assert not is_stabilization_reason(reason)
    assert _is_pinnable(reason)


def test_invalid_source_and_real_errors_cannot_pass_expected_zero():
    from checks.custom import CustomCommandCheck

    spec = _spec()
    check = CustomCommandCheck()
    for output in ("NO_SOURCE", "INVALID_START_TIME", "NO_LINES_THIS_BOOT",
                   "COUNT=4 SCOPE=BOOT_FALLBACK START=" + BOOT_TIME):
        item = {
            "name": spec["name"], "command": spec["command"],
            "output": output, "expected": "0", "expected_min": None,
            "expected_max": None, "expected_regex": None,
            "on_fail": spec["on_fail"],
        }
        ok, reason = check.validate({"results": [item], "skipped": False}, {})
        assert ok is False
        assert output in reason
