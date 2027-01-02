"""
checks/boot_frames.py - 재부팅한 뒤 켜진 채널마다 첫 프레임이 들어온 시각을 재고, 제때 왔는지 판정

reboot_same_config 케이스가 재부팅 직후에 쓴다. 보드는 읽기만 한다.

첫 프레임 시각은 gstApp 스냅샷의 누적 프레임 수(enc_queue_input)에서 거꾸로 셈한 추정값이다.
  스냅샷을 쓴 시각(부팅 뒤 초) - 누적 프레임 수 / 설정 fps
그 사이에 놓친 프레임만큼 실제보다 늦게 나온다. 2026-10-19 보드 표본(1채널 15fps)은 35.1초였다.

제품이 스스로 되살린 부팅도 첫 기동은 실패한 것이다. 케이스가 재부팅 전에 RECORD 에 적어 둔 복구
횟수와 지금의 횟수가 다르면 실패로 본다. 보드가 복구 기록 없이 한 번 더 재부팅한 것은 알 수 없다.

이 점검이나 함께 돈 다른 점검이 실패하면 이번 부팅의 kern.log 를 이 점검의 결과(data.kern_log)에
담는다. 보드가 재부팅에서 돌아오지 않으면 이 점검까지 오지 못하므로 담을 수 없다.

설정 (checks.boot_frames). 켜지 않은 케이스에서는 돌리지 않고 결과에도 남지 않는다:
  enabled: true
  limit_sec: 120   # 부팅 뒤 이 시간 안에 모든 채널의 첫 프레임이 와야 한다
스냅샷 경로는 checks.frame_flow.path 를 쓴다.
"""
from __future__ import annotations

import json
import time

from checks.base_check import BaseCheck
from checks.frame_flow import CHANNEL_ENABLE_KEYS, EDGECONF_PATH, _channels, _is_number

DEFAULT_LIMIT_SEC = 120
POLL_SEC = 5
RECORD = "/root/shared_v/pim_boot_frames"
# 지금까지의 복구 시도 횟수. 케이스의 reboot_command 가 재부팅 전에 같은 명령의 답을 RECORD 에 적는다.
RECOVERY_COUNT = "jq '[.actions[].attempted] | add' /var/lib/pim-camera/recovery/state.json 2>/dev/null || echo 0"
# 마지막 부팅의 첫 줄부터 끝까지, 길면 뒤쪽 3000줄. 로그가 도중에 회전했으면 있는 것만 나온다.
# 이 파일에는 notice 이상만 들어와 'Booting Linux' 줄이 없다. 커널 시각이 줄어든 곳을 새 부팅으로 본다.
# 같은 부팅에서도 앞뒤 줄의 시각이 조금 뒤바뀔 수 있어 1초 넘게 줄었을 때만이다.
KERN_LOG_COMMAND = ("awk 'match($0, /\\[ *[0-9]+\\.[0-9]+\\]/) "
                    "{t=substr($0, RSTART+1, RLENGTH-2)+0; if (t<prev-1) n=0; prev=t} {a[n++]=$0} "
                    "END{for(i=(n>3000?n-3000:0);i<n;i++)print a[i]}' /var/log/cantops/kern.log 2>/dev/null || true")


def boot_command(path: str) -> str:
    """가동 시간(U), 스냅샷(S), 설정(E), 재부팅 전(R)과 지금(N)의 복구 횟수. 못 읽어도 exit 0 이다."""
    keys = ",".join([".VHL_CAM.fps"] + [key for _ch, key in CHANNEL_ENABLE_KEYS])
    return ("printf 'U='; cut -d. -f1 /proc/uptime; "
            f"printf 'S='; cat {path} 2>/dev/null | tr -d '\\n'; echo; "
            f"printf 'E='; jq -c '[{keys}]' {EDGECONF_PATH} 2>/dev/null | tr -d '\\n'; echo; "
            f"printf 'R='; cat {RECORD} 2>/dev/null | tr -d '\\n'; echo; "
            f"printf 'N='; {RECOVERY_COUNT}")


def _json(text):
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def _read(output) -> dict:
    """보드의 답을 결과에 남길 값으로 바꾼다. 못 읽은 것은 None 이다."""
    fields = {line[0]: line[2:].strip() for line in (output or "").splitlines() if line[1:2] == "="}
    snap, conf = _json(fields.get("S")), _json(fields.get("E"))
    first: dict = {}
    if (isinstance(conf, list) and len(conf) == 1 + len(CHANNEL_ENABLE_KEYS)
            and _is_number(conf[0]) and conf[0] > 0):
        at = snap.get("observed_monotonic_ms") if isinstance(snap, dict) else None
        seen = _channels(snap) if _is_number(at) else {}
        for (channel, _key), on in zip(CHANNEL_ENABLE_KEYS, conf[1:]):
            if on is True:
                count = (seen.get(channel) or {}).get("counter")
                first[channel] = round(at / 1000 - count / conf[0], 1) if count else None
    uptime = fields.get("U", "")
    return {"uptime_sec": int(uptime) if uptime.isdigit() else None, "first_frame_sec": first,
            "recoveries": [fields.get("R") or None, fields.get("N") or None]}


def _problems(data: dict, limit: float) -> list[str]:
    if data["uptime_sec"] is None:
        return ["could not read the board"]
    found = [] if data["first_frame_sec"] else ["edgeconf unreadable or no enabled channel"]
    for channel, sec in data["first_frame_sec"].items():
        if sec is None:
            found.append(f"{channel} no frames {data['uptime_sec']}s after boot")
        elif sec > limit:
            found.append(f"{channel} first frame later than {limit}s")
    before, after = data["recoveries"]
    if before is None:
        found.append("no reboot record")
    elif before != after:
        found.append(f"camera recovery count {before} -> {after} since the reboot")
    return found


class BootFramesCheck(BaseCheck):
    name = "boot_frames"

    def wanted(self, config: dict) -> bool:
        return bool((config.get("boot_frames") or {}).get("enabled"))

    def collect(self, ssh, config: dict) -> dict:
        limit = config["boot_frames"].get("limit_sec", DEFAULT_LIMIT_SEC)
        command = boot_command(config["frame_flow"]["path"])
        began = time.monotonic()
        while True:
            data = _read(ssh.run(command))
            first = data["first_frame_sec"]
            if first and None not in first.values():
                break
            if (data["uptime_sec"] or 0) > limit or time.monotonic() - began > limit:
                break
            time.sleep(POLL_SEC)
        return data

    def after_failure(self, ssh) -> dict:
        return {"kern_log": ssh.run(KERN_LOG_COMMAND)}

    def validate(self, data: dict, config: dict) -> tuple[bool, str]:
        found = _problems(data, config["boot_frames"].get("limit_sec", DEFAULT_LIMIT_SEC))
        times = ", ".join(f"{channel} {sec}s" for channel, sec in data["first_frame_sec"].items() if sec is not None)
        return (not found, "; ".join(found + ([f"first frame after boot: {times}"] if times else [])))
