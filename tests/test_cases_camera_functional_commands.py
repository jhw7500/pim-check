"""camera_functional plan 2개의 점검 명령을 실제로 실행해 판정을 확인한다. 보드에는 접속하지 않는다.

runtime 설정 대조: YAML `>-` 는 더 들여쓴 줄의 줄바꿈을 그대로 남긴다. 그래서 jq 식과 파일 경로가 다른 명령으로
끊겨, 설정이 같아도 항상 FAIL 이었다.

녹화 파일: 부팅 뒤 첫 녹화는 분 중간에 시작해 분 정각에 끊기므로 60초보다 짧다. 이것을 고르면
정상 보드가 FAIL 이고, 같은 FAIL 이 이어지면 monitor 가 두 번째 녹화를 기다리지 않고 끝낸다.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from plan import load_plan
from verify_retry import is_stabilization_reason

PLANS = Path(__file__).resolve().parents[1] / "profiles" / "plans"
NAMES = ["smoke_camera_functional", "channel_camera_functional"]

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")


def _config(ch0_enable: bool = True) -> dict:
    channel = {"enable": False, "vflip": False, "hflip": False, "ae_on": True,
               "ae_gain": 1, "awb": "auto", "bps": [2048, 1024]}
    return {"VHL_CAM": {"fps": 15,
                        "i2c2": {"ch0": {**channel, "enable": ch0_enable}, "ch1": channel},
                        "i2c1": {"ch2": channel, "ch3": channel}}}


def _run(tmp_path: Path, name: str, runtime: dict | None) -> str:
    (tmp_path / "edgeconf.json").write_text(json.dumps(_config()), encoding="utf-8")
    if runtime is not None:
        (tmp_path / "runtime.json").write_text(json.dumps(runtime), encoding="utf-8")
    plan = load_plan(str(PLANS / f"{name}.yaml"))
    command = plan.case_overrides["checks"]["custom_commands"][0]["command"]
    command = command.replace("/root/shared_v/edgeconf_pim.json", str(tmp_path / "edgeconf.json"))
    command = command.replace("/run/pim-camera/config/pim_runtime.json",
                              str(tmp_path / "runtime.json"))
    result = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=20, check=False)
    return result.stdout.strip()


@pytest.mark.parametrize("name", NAMES)
def test_same_runtime_config_passes(tmp_path, name):
    assert _run(tmp_path, name, _config()) == "OK"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("runtime", [_config(ch0_enable=False), None], ids=["different", "missing"])
def test_different_or_missing_runtime_config_fails(tmp_path, name, runtime):
    assert _run(tmp_path, name, runtime).startswith("FAIL:RUNTIME_")


FIRST, SECOND, THIRD = "20261223_0101", "20261223_0102", "20261223_0103"


def _tool(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _run_media(tmp_path: Path, name: str, journal: list[str], seconds: dict[str, float]) -> str:
    """녹화 파일 점검을 실행한다. journal 은 완성 로그의 순서, seconds 는 파일별 길이(초)다."""
    bins, sd, shm = tmp_path / "bin", tmp_path / "sd", tmp_path / "shm"
    for folder in (bins, sd, shm):
        folder.mkdir()
    for session, length in seconds.items():
        (sd / f"PIM_{session}-ch0.mp4").write_text(str(length), encoding="utf-8")
    (tmp_path / "edgeconf.json").write_text(json.dumps(_config()), encoding="utf-8")
    _tool(bins / "journalctl",
          f"printf 'gstApp: Session complete: %s\\n' {' '.join(journal)}\n" if journal else "")
    # 가짜 ffprobe: 마지막 인자인 파일의 내용을 길이로 낸다
    _tool(bins / "ffprobe", """for f; do :; done
printf '{"streams":[{"codec_name":"hevc","width":1920,"height":1080,"avg_frame_rate":"15/1",'
printf '"bit_rate":"2048000"}],"format":{"duration":"%s"}}' "$(cat "$f")"
""")
    plan = load_plan(str(PLANS / f"{name}.yaml"))
    command = plan.case_overrides["checks"]["custom_commands"][1]["command"]
    for board, local in (("/root/shared_v/edgeconf_pim.json", "edgeconf.json"),
                         ("/mnt/sd_cam", "sd"), ("/dev/shm/recordings", "shm")):
        command = command.replace(board, str(tmp_path / local))
    result = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=20, check=False,
                            env={**os.environ, "PATH": f"{bins}:{os.environ['PATH']}"})
    return result.stdout.strip()


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("journal", [[], [FIRST], [FIRST, FIRST]], ids=["none", "first", "repeated"])
def test_only_first_recording_after_boot_keeps_waiting(tmp_path, name, journal):
    out = _run_media(tmp_path, name, journal, {FIRST: 43.3})
    assert out == "NEED_2_FINALIZES_AFTER_BOOT"
    assert is_stabilization_reason(out)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("journal,seconds", [
    ([FIRST, SECOND], {FIRST: 43.3, SECOND: 59.2}),
    ([FIRST, SECOND, THIRD], {FIRST: 43.3, SECOND: 43.3, THIRD: 59.2}),
], ids=["second", "latest"])
def test_latest_recording_from_the_second_passes(tmp_path, name, journal, seconds):
    assert _run_media(tmp_path, name, journal, seconds) == "OK"


@pytest.mark.parametrize("name", NAMES)
def test_short_second_recording_still_fails(tmp_path, name):
    out = _run_media(tmp_path, name, [FIRST, SECOND], {FIRST: 59.2, SECOND: 43.3})
    assert out == "FAIL:MEDIA_METADATA"
    assert not is_stabilization_reason(out)
