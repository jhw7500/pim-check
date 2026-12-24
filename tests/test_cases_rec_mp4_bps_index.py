"""녹화 파일 bitrate 는 edgeconf bps[0](녹화)과 비교한다 — bps[1](RTSP)이 아니다 (#208).

gstApp util.h 는 STREAM_REC=0, STREAM_RTSP=1 이고 녹화 인코더는 bps[STREAM_REC] 를 쓴다.
두 값을 다르게 둔 edgeconf 로 점검 명령을 실제로 실행해 판정을 확인한다. 보드에는 접속하지 않는다.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest
import yaml

PROFILES = Path(__file__).resolve().parents[1] / "profiles"
PATHS = [".i2c2.ch0", ".i2c2.ch1", ".i2c1.ch2", ".i2c1.ch3"]
REC_KBPS, RTSP_KBPS = 2048, 1024
# 부팅 뒤 첫 녹화는 짧아서 점검이 건너뛴다. 두 번째 녹화를 점검한다
FIRST_SESSION, SESSION = "20261223_0101", "20261223_0102"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")


def _checks() -> list[tuple[str, str, str]]:
    """녹화 bitrate 를 edgeconf bps 와 비교하는 점검 (파일, 이름, 명령) — 케이스와 plan 전부."""
    found = []
    for folder in ("cases", "plans"):
        for path in sorted((PROFILES / folder).glob("*.yaml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if folder == "plans":
                doc = doc.get("case_overrides") or {}
            for item in (doc.get("checks") or {}).get("custom_commands") or []:
                command = str(item.get("command", ""))
                if "bit_rate" in command and re.search(r"\.bps\b", command):
                    found.append((path.stem, item["name"], command))
    return found


def _params():
    for source, name, command in _checks():
        named = re.match(r"ch(\d) ", name)
        # plan 점검은 이름에 채널이 없고, 켜진 채널 하나를 edgeconf 에서 고른다
        for ch in [int(named.group(1))] if named else range(4):
            yield pytest.param(command, ch, id=f"{source}-ch{ch}")


def _tool(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _run(tmp_path: Path, command: str, ch: int, recorded_kbps: int) -> str:
    """점검 명령을 임시 폴더에서 실행한다. 녹화 파일의 실측값은 가짜 ffprobe 가 낸다."""
    bins, sd, shm = tmp_path / "bin", tmp_path / "sd", tmp_path / "shm"
    for folder in (bins, sd, shm):
        folder.mkdir()
    (sd / f"PIM_{SESSION}-ch{ch}.mp4").write_bytes(b"x")

    cam: dict = {"i2c1": {}, "i2c2": {}}
    for i, key in enumerate(PATHS):
        bus, name = key.strip(".").split(".")
        # 다른 채널의 값을 잘못 읽으면 드러나도록 범위 밖 값을 넣는다
        cam[bus][name] = {"enable": i == ch,
                          "bps": [REC_KBPS, RTSP_KBPS] if i == ch else [9000, 9000]}
    (tmp_path / "edgeconf.json").write_text(json.dumps({"VHL_CAM": cam}), encoding="utf-8")
    (tmp_path / "boot_id").write_text("boot\n", encoding="utf-8")
    (tmp_path / "anchor").write_text("2026-12-23 01:00:00\nboot\n", encoding="utf-8")
    (tmp_path / "local0.log").write_text("".join(
        f"2026-12-23 01:0{i}:30 chk_cam_operate.sh: {s} completed: 1 files\n"
        for i, s in ((1, FIRST_SESSION), (2, SESSION))), encoding="utf-8")

    bps = recorded_kbps * 1000
    meta = json.dumps({"streams": [{"codec_name": "hevc", "width": 1920, "height": 1080,
                                    "avg_frame_rate": "15/1", "bit_rate": str(bps)}],
                       "format": {"duration": "60.0", "size": "1"}})
    _tool(bins / "ffprobe", f"case \"$*\" in *json*) echo '{meta}';; *) echo {bps};; esac\n")
    _tool(bins / "journalctl", f"printf 'gstApp: Session complete: %s\\n' {FIRST_SESSION} {SESSION}\n")

    for board, local in (("/root/shared_v/edgeconf_pim.json", "edgeconf.json"),
                         ("/proc/sys/kernel/random/boot_id", "boot_id"),
                         ("/tmp/pim_check_anchor", "anchor"),
                         ("/var/log/cantops/local0.log", "local0.log"),
                         ("/mnt/sd_cam", "sd"), ("/dev/shm/recordings", "shm")):
        command = command.replace(board, str(tmp_path / local))
    result = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True,
                            timeout=20, check=False,
                            env={**os.environ, "PATH": f"{bins}:{os.environ['PATH']}"})
    return result.stdout.strip()


def test_every_edgeconf_based_bitrate_check_is_found():
    """점검을 하나도 못 찾아 아래 시험이 빈 채로 통과하는 일을 막는다."""
    assert Counter(source for source, *_ in _checks()) == {
        "720p_2ch": 2, "720p_4ch": 4, "fhd_3ch_012": 3, "fhd_4ch": 4,
        "channel_camera_functional": 1, "smoke_camera_functional": 1,
    }


@pytest.mark.parametrize("command,ch", _params())
def test_recording_at_rec_bitrate_passes(tmp_path, command, ch):
    assert _run(tmp_path, command, ch, REC_KBPS) == "OK"


@pytest.mark.parametrize("command,ch", _params())
def test_recording_at_rtsp_bitrate_fails(tmp_path, command, ch):
    """녹화가 RTSP 값으로 나오면 설정이 잘못 적용된 것이다."""
    assert _run(tmp_path, command, ch, RTSP_KBPS).startswith("FAIL:")
