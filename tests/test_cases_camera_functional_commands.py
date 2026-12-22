"""camera_functional plan 2개의 runtime 설정 대조 명령이 실제로 두 파일을 비교하는지 확인한다.

YAML `>-` 는 더 들여쓴 줄의 줄바꿈을 그대로 남긴다. 그래서 jq 식과 파일 경로가 다른 명령으로
끊겨, 설정이 같아도 항상 FAIL 이었다. 명령을 실제로 실행해 판정을 본다. 보드에는 접속하지 않는다.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from plan import load_plan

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
