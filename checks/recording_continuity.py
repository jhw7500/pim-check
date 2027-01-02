"""
checks/recording_continuity.py - 최근 N분의 녹화 파일이 빠짐없이 있고, 열리고, 길이가 맞는지 판정

RecordingCheck 가 checks.recording.continuity 설정이 있을 때만 쓴다. 보드는 읽기만 한다.

녹화 파일 규칙 (gstApp muxSinkBin.cpp, pim-package chk_cam_operate.sh·ord):
  - 이름은 <차량>_<YYYYMMDD>_<HHMM>00-ch<N>.<mp4|ts>. 시각은 보드 지역 시각으로 적은 시작 분이다.
  - 켜진 채널마다 파일 하나이고 길이는 .VHL_CAM.recording_time 분이다.
  - 다 쓴 파일만 최종 폴더(/mnt/sd_cam, SD 를 못 쓰면 /dev/shm/recordings)로 옮긴다. ord 는 파일이
    많아지면 오래된 시간대를 /mnt/sd_cam/recycle/<YYYYMMDD_HH>/ 로 옮긴다.

구간의 시작은 처음 읽을 때 정하고 그 접속이 끝날 때까지 뒤로 밀지 않는다. 다시 읽는 동안 구간을
밀면 앞에서 본 빈 분이 구간을 벗어나 통과한다.

파일 이름이 시각이라, 판정할 녹화가 시작된 뒤에 보드 시계가 1분 이상 바뀌거나 재부팅하면 판정할 수
없어 실패로 끝낸다. 그 전(NTP 첫 동기화 등)이면 구간을 새로 잡는다. 처음 읽기 전에 바뀐 것은 알 수
없다. startup_grace_sec 안이면 그때 쓰던 파일까지 판정에서 빠지고, 그 뒤면 빠진 분으로 나온다.

설정 (checks.recording.continuity, 기본 없음 = 끔):
  window_min: 30              # 판정할 구간(분)
  duration_tolerance_sec: 5   # 파일 길이 허용 오차
  settle_sec: 150             # 다 쓴 파일이 최종 폴더에 나타날 때까지의 여유
  startup_grace_sec: 180      # 부팅 뒤 녹화가 자리 잡을 때까지 판정에서 빼는 시간
"""
from __future__ import annotations

import json
import re
import shlex
from datetime import datetime, timedelta
from weakref import WeakKeyDictionary

from checks.frame_flow import CHANNEL_ENABLE_KEYS, EDGECONF_PATH

WAIT_TOKEN = "NEED_RECORDING_WINDOW"
DEFAULTS = {"window_min": 30, "duration_tolerance_sec": 5, "settle_sec": 150, "startup_grace_sec": 180}
MINUTE = timedelta(minutes=1)
# (폴더, 깊이). 같은 이름이 여러 곳에 있으면 뒤의 것을 쓴다.
FOLDERS = (("/mnt/sd_cam/recycle", 2), ("/dev/shm/recordings", 1), ("/mnt/sd_cam", 1))
_NAME = re.compile(r"_(\d{8}_\d{4})\d\d-(ch[0-3])\.(?:mp4|ts)$")
_SHOWN = 5  # 사유 한 줄에 적을 파일·빈 구간 수
# 접속마다 마지막으로 읽은 (부팅 시각, 구간의 시작, 읽은 시각). 플랜은 케이스마다 새로 접속한다.
_last_read: WeakKeyDictionary = WeakKeyDictionary()
# 시각과 가동 시간을 따로 읽어 생기는 차이. 부팅 시각이 이보다 달라지면 시계가 바뀐 것이다.
_CLOCK_JITTER = timedelta(seconds=5)


def settings(config: dict) -> dict | None:
    """켜져 있으면 기본값을 채운 설정, 아니면 None."""
    value = (config.get("recording") or {}).get("continuity")
    return {**DEFAULTS, **value} if value else None


def state_command() -> str:
    """보드 시각(N), 가동 시간(U), 설정(E). 설정을 못 읽어도 exit 0 이다 (ssh.run 은 exit≠0 에 None)."""
    keys = ",".join([".VHL_CAM.recording_time"] + [key for _ch, key in CHANNEL_ENABLE_KEYS])
    return ("date +N=%Y%m%d%H%M%S; printf 'U='; cut -d. -f1 /proc/uptime; "
            f"printf 'E='; jq -c '[{keys}]' {EDGECONF_PATH} 2>/dev/null | tr -d '\\n'; echo")


def files_command(back_min: int) -> str:
    """최근 back_min 분의 구간에 걸릴 수 있는 녹화 파일(F). 폴더가 없어도 exit 0 이다.

    수정 시각으로 미리 줄인다. 녹화가 끝난 시각이거나 최종 폴더에 복사된 시각이라 끝난 시각보다
    이르지 않다. 여유 5분을 더 둔다.
    """
    return "".join(
        f"find {folder} 2>/dev/null -mindepth {depth} -maxdepth {depth} -type f -mmin -{back_min + 5} "
        "-name '*-ch[0-3].*' -printf 'F=%p\\n'; "
        for folder, depth in FOLDERS) + "true"


def probe_command(paths: list[str]) -> str:
    """파일마다 "경로<TAB>길이(초)". 열리지 않는 파일은 길이가 비어 있다."""
    names = " ".join(shlex.quote(p) for p in paths)
    return (f"for f in {names}; do D=$(nice -n 19 ffprobe -v error -show_entries format=duration "
            "-of csv=p=0 \"$f\" 2>/dev/null); printf '%s\\t%s\\n' \"$f\" \"$D\"; done")


def _parse(output: str) -> dict:
    data: dict = {"now": None, "uptime_sec": None, "recording_min": None, "channels": None, "start": None,
                  "moved_sec": None, "files": {}}
    for line in output.splitlines():
        key, _, value = line.partition("=")
        if key == "N" and re.fullmatch(r"\d{14}", value):
            data["now"] = value
        elif key == "U" and value.isdigit():
            data["uptime_sec"] = int(value)
        elif key == "E":
            try:
                conf = json.loads(value)
            except ValueError:
                continue
            if (len(conf) == 1 + len(CHANNEL_ENABLE_KEYS) and type(conf[0]) is int and conf[0] > 0
                    and all(isinstance(v, bool) for v in conf[1:])):
                data["recording_min"] = conf[0]
                data["channels"] = [ch for (ch, _key), on in zip(CHANNEL_ENABLE_KEYS, conf[1:]) if on]
    data["durations"] = {}
    return data


def _time(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y%m%d%H%M%S")


def _boot(data: dict) -> datetime:
    return _time(data["now"]) - timedelta(seconds=data["uptime_sec"])


def _steady(data: dict, cfg: dict) -> datetime:
    """판정할 수 있는 첫 분. 부팅 뒤 startup_grace_sec 안에 시작한 파일이 담는 분은 모두 뺀다.

    그 파일은 짧을 수 있고, 그사이 시계가 맞춰졌으면 옛 시각의 이름이다.
    """
    grace_end = (_boot(data) + timedelta(seconds=cfg["startup_grace_sec"])).replace(second=0)
    return grace_end + data["recording_min"] * MINUTE


def _window(data: dict, cfg: dict) -> tuple[datetime, datetime]:
    """지금 읽은 시각으로 잡은 구간의 (첫 분, 마지막 분). 마지막 분의 파일은 settle_sec 전에 이미 끝났다."""
    settled = (_time(data["now"]) - timedelta(seconds=cfg["settle_sec"])).replace(second=0)
    last = settled - data["recording_min"] * MINUTE
    return last - (cfg["window_min"] - 1) * MINUTE, last


def _minutes(data: dict, cfg: dict) -> tuple[list[datetime], int]:
    """(지금 판정할 수 있는 분, 구간이 다 차려면 더 기다릴 분)."""
    first, last = _window(data, cfg)
    start = _time(data["start"])
    return [start + i * MINUTE for i in range((last - start) // MINUTE + 1)], max(0, (start - first) // MINUTE)


def _starts(data: dict, channel: str) -> dict[datetime, str]:
    return {datetime.strptime(stamp, "%Y%m%d_%H%M"): path
            for stamp, path in data["files"].get(channel, {}).items()}


def _covers(start: datetime, minute: datetime, data: dict) -> bool:
    return start <= minute < start + data["recording_min"] * MINUTE


def _judged(data: dict, channel: str, minutes: list[datetime]) -> list[tuple[datetime, str]]:
    """구간에 조금이라도 걸친 파일. 구간 앞에서 시작한 파일도 들어간다."""
    return sorted((s, p) for s, p in _starts(data, channel).items()
                  if any(_covers(s, m, data) for m in minutes))


def _set_start(ssh, data: dict, cfg: dict) -> None:
    """판정할 첫 분(start)을 정한다. 시계가 바뀌었거나 재부팅해 판정할 수 없으면 moved_sec 만 적는다."""
    now, boot = _time(data["now"]), _boot(data)
    start = max(_window(data, cfg)[0], _steady(data, cfg))
    boot_before, before, read_at = _last_read.get(ssh, (boot, start, now))
    moved = abs(boot - boot_before)
    if moved > _CLOCK_JITTER and before > read_at:  # 판정할 녹화가 아직 시작되지 않았다
        # 쓰고 있던 파일은 옛 시각의 이름이라 그 파일이 끝난 뒤부터 본다
        start = max(start, now.replace(second=0) + data["recording_min"] * MINUTE)
    elif moved >= MINUTE:
        data["moved_sec"] = int(moved.total_seconds())
        return
    else:
        start = before
    _last_read[ssh] = boot, start, now
    data["start"] = f"{start:%Y%m%d%H%M%S}"


def collect(ssh, cfg: dict) -> dict:
    data = _parse(ssh.run(state_command()) or "")
    if data["now"] is None or data["uptime_sec"] is None or not data["channels"]:
        return data
    _set_start(ssh, data, cfg)
    if data["start"] is None:
        return data
    back_min = max(0, (_time(data["now"]) - _time(data["start"])) // MINUTE)
    for line in (ssh.run(files_command(back_min)) or "").splitlines():
        if line.startswith("F=") and (m := _NAME.search(line)):
            data["files"].setdefault(m.group(2), {})[m.group(1)] = line[2:]
    minutes, waiting = _minutes(data, cfg)
    if waiting:
        return data  # 구간이 차기 전에는 파일을 열어 보지 않는다
    wanted = [path for ch in data["channels"] for _start, path in _judged(data, ch, minutes)]
    output = ssh.run(probe_command(wanted)) if wanted else None
    for line in (output or "").splitlines():
        path, _, value = line.partition("\t")
        try:
            data["durations"][path] = float(value)
        except ValueError:
            pass  # 열리지 않은 파일은 적지 않는다
    return data


def _ranges(minutes: list[datetime]) -> str:
    """이어진 분을 묶어 적는다: 14:05~14:07, 14:20."""
    groups: list[list[datetime]] = []
    for m in minutes:
        if groups and m - groups[-1][-1] == MINUTE:
            groups[-1].append(m)
        else:
            groups.append([m])
    return _listed([f"{g[0]:%H:%M}" + (f"~{g[-1]:%H:%M}" if len(g) > 1 else "") for g in groups])


def _listed(items: list[str]) -> str:
    more = len(items) - _SHOWN
    return ", ".join(items[:_SHOWN]) + (f" and {more} more" if more > 0 else "")


def validate(data: dict, cfg: dict) -> tuple[bool, str]:
    if data["now"] is None or data["uptime_sec"] is None:
        return (False, f"board clock or uptime not read — {WAIT_TOKEN}")
    if data["channels"] is None:
        return (False, "edgeconf unreadable: recording_time or ch0..ch3 enable")
    if not data["channels"]:
        return (False, "no enabled channel, nothing is recorded")

    if data["start"] is None:
        return (False, f"board clock changed or board rebooted during the recording (moved {data['moved_sec']}s)")

    minutes, waiting = _minutes(data, cfg)
    length = data["recording_min"] * 60
    tolerance = cfg["duration_tolerance_sec"]
    problems, counts = [], []
    for ch in data["channels"]:
        starts = _starts(data, ch)
        missing = [m for m in minutes if not any(_covers(s, m, data) for s in starts)]
        if missing:
            problems.append(f"{ch} no recording for {len(missing)} min: {_ranges(missing)}")
        judged = [] if waiting else _judged(data, ch, minutes)
        durations = [(s, data["durations"].get(p)) for s, p in judged]
        unreadable = [f"{s:%H:%M}" for s, d in durations if d is None]
        if unreadable:
            problems.append(f"{ch} {len(unreadable)} files do not open: {_listed(unreadable)}")
        wrong = [f"{s:%H:%M}={d:.1f}s" for s, d in durations if d is not None and abs(d - length) > tolerance]
        if wrong:
            problems.append(f"{ch} {len(wrong)} files are not {length}s ±{tolerance}s: {_listed(wrong)}")
        counts.append(f"{ch} {len(judged)} files")
    if problems:
        return (False, "; ".join(problems))
    if waiting:
        return (False, f"no gap in the first {len(minutes)} min since boot, "
                       f"{waiting} more min to cover {cfg['window_min']} min — {WAIT_TOKEN}")
    return (True, f"OK ({minutes[0]:%H:%M}~{minutes[-1]:%H:%M}, {', '.join(counts)}, "
                  f"{length}s ±{tolerance}s each)")
