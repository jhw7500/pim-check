"""고장 나도 통과하던 케이스·설정이 실패를 내는지 본다 — 과열 경고, eMMC 녹화, 설정 케이스, 릴리스 plan."""
from __future__ import annotations

import pathlib
import subprocess

import pytest
import yaml

from config import load_profile
from plan import load_plan, plan_runtime_profile, resolve_cases
from reporter import Reporter

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROFILES = str(ROOT / "profiles")


def test_shipped_profile_does_not_downgrade_overheating_to_a_warning():
    """base.yaml 의 알려진 이슈가 기준을 넘은 온도를 경고로 바꾸지 않는다."""
    profile = load_profile(PROFILES)
    results = [{"name": "thermal", "passed": False, "reason": "Temperature 120.0 > max 93",
                "data": {}, "duration_ms": 1}]
    Reporter().format(results, None, 1, 1, known_issues=profile.get("known_issues"))
    assert "known_issue" not in results[0]


# --- eMMC 에 녹화되는지 ---

@pytest.mark.parametrize("case", ["board_hw_check", "verify_sd_missing"])
@pytest.mark.parametrize("files, expected", [
    ([], "0"),
    (["sd_cam/20270102/0900-ch0.mp4"], "1"),
    (["sd_cam/a-ch0.ts", "sd/b-ch1.mp4", "sd_cam/a.srt", "data/c.mp4"], "2"),
])
def test_recording_on_the_emmc_is_counted(case, files, expected, tmp_path):
    """SD 가 마운트되지 않으면 제품이 쓰는 /mnt/sd_cam 은 eMMC 위의 폴더다."""
    rows = [i for i in load_profile(PROFILES, case=case)["checks"]["custom_commands"] if "eMMC" in i["name"]]
    assert len(rows) == 1 and rows[0]["expected"] == "0"
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    command = rows[0]["command"].replace("/mnt", str(tmp_path))
    out = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=10)
    assert (out.returncode, out.stdout.strip()) == (0, expected)


# --- 값을 쓰지 않고 읽기만 하던 설정 케이스 ---

@pytest.mark.parametrize("path", sorted((ROOT / "profiles/generated").glob("gen_ord_*.yaml")), ids=lambda p: p.stem)
def test_ord_vcm_case_writes_every_value_it_expects(path):
    case = yaml.safe_load(path.read_text())
    written = {**case["setup"]["edgeconf_changes"], **case["setup"]["ord_vcm_changes"]}
    commands = case["checks"]["custom_commands"]
    expected = {i["name"].split()[1]: i["expected"] for i in commands if i["name"].startswith("config ")}
    assert {k: str(v).lower() for k, v in written.items()} == expected
    assert all(k.startswith((".ORD", ".VCM", ".ETC")) for k in case["setup"]["ord_vcm_changes"])
    assert case["setup"]["reboot_after"] is True
    assert [i["command"] for i in commands if "pgrep" in i["command"]] == [
        f"pgrep -x {p} > /dev/null && echo RUNNING || echo STOPPED" for p in ("ord", "vcm")]


# --- 카메라 주소를 읽지 못했을 때 ---

ADDRESS_ITEMS = [(p.stem, i) for p in sorted((ROOT / "profiles/generated").glob("*.yaml"))
                 for i in yaml.safe_load(p.read_text())["checks"].get("custom_commands") or []
                 if i["command"].startswith("i2cdetect")]


def _scan(*found):
    rows = [f"{r}0: " + " ".join(f"{r}{c:x}" if f"{r}{c:x}" in found else "--" for c in range(16)) for r in range(8)]
    return "\n".join(["     " + "  ".join("0123456789abcdef"), *rows]) + "\n"


@pytest.mark.parametrize("scan, output", [
    (None, "NO_SCAN"),                       # 도구가 없거나 버스를 열지 못함
    (_scan().split("40:")[0], "NO_SCAN"),    # 도중에 끊김
    (_scan(), ""),
    (_scan("11", "12", "48"), "11,12"),
], ids=["tool-failed", "cut-short", "no-camera", "dual"])
def test_failed_address_scan_is_not_read_as_no_camera(scan, output, tmp_path):
    """기대값이 빈 출력인 항목은 i2cdetect 가 실패해도 통과했다."""
    tool = tmp_path / "i2cdetect"
    tool.write_text("#!/bin/sh\nexit 1\n" if scan is None else f"#!/bin/sh\ncat <<'E'\n{scan}E\n")
    tool.chmod(0o755)
    assert {i["expected"] for _, i in ADDRESS_ITEMS} == {"", "11,12"}
    outputs = {subprocess.run(["sh", "-c", c], capture_output=True, text=True, timeout=10,
                              env={"PATH": f"{tmp_path}:/usr/bin:/bin"}).stdout.strip()
               for c in {i["command"] for _, i in ADDRESS_ITEMS}}
    assert outputs == {output}


# --- 릴리스 plan ---

def test_release_plan_watches_frames_in_every_case():
    plan = load_plan(str(ROOT / "profiles/plans/release_next.yaml"))
    cases = [n for _, n in resolve_cases(plan, PROFILES)]
    flow = {n: plan_runtime_profile(plan, load_profile(PROFILES, case=n))["checks"]["frame_flow"] for n in cases}
    assert all(f["enabled"] is True for f in flow.values())
    # 앱을 일부러 끝내는 케이스만 빠진다
    assert [n for n, f in flow.items() if not f["path"]] == ["process_restart_smoke"]
