"""
checks/frame_watch.py - 몇 시간 동안 채널별 fps, 재부팅, gstApp 재시작, gstApp 메모리를 이어서 기록하고 판정

FrameFlowCheck 가 checks.frame_flow.watch_hours 설정이 있을 때만 쓴다. 보드는 읽기만 한다.

감시 반복(Engine.run_monitor)이 읽을 때마다 gstApp.json 의 누적 프레임 수(enc_queue_input)를 앞에서 읽은
값과 비교한다. 수가 이어지므로 읽는 사이에 지나간 프레임도 모두 들어간다. gstApp 이 재시작하면 수를
0 부터 다시 세고 pid 가 바뀐다.

watch_hours 가 차기 전에는 이상을 보아도 NEED_FRAME_WATCH 를 붙여 기다리는 중으로 두고 끝까지 기록한다.
다 차면 그때까지 본 이상이 하나라도 있으면 실패다. 읽을 때마다 사유에 그때의 fps 와 메모리를 적으므로
중간에 끊겨도 이벤트 기록에 남는다.

기록은 접속마다 하나다. 플랜은 케이스마다 새로 접속한다.
"""
from __future__ import annotations

import json
import time
from weakref import WeakKeyDictionary

from checks.frame_flow import (CHANNEL_ENABLE_KEYS, DEFAULT_FPS_TOLERANCE_PCT, EDGECONF_PATH, _channels,
                               _is_number)

WAIT_TOKEN = "NEED_FRAME_WATCH"
START_WAIT_SEC = 300  # 이 안에 읽은 값에서 켜진 채널의 프레임이 모두 보여야 감시를 시작한다
_SHOWN = 5  # 사유 한 줄에 이상마다 적을 횟수
_watches: WeakKeyDictionary = WeakKeyDictionary()


def watch_command(path: str) -> str:
    """보드 시각(N), 스냅샷(S), 설정(E), gstApp 메모리 kB(R). 못 읽은 것은 빈 값이고 늘 exit 0 이다."""
    keys = ",".join([".VHL_CAM.fps"] + [key for _ch, key in CHANNEL_ENABLE_KEYS])
    return ("date +N='%m-%d %H:%M'; "
            f"printf 'S='; cat {path} 2>/dev/null | tr -d '\\n'; echo; "
            f"printf 'E='; jq -c '[{keys}]' {EDGECONF_PATH} 2>/dev/null | tr -d '\\n'; echo; "
            f"P=$(jq -r .pid {path} 2>/dev/null); "
            "printf 'R='; grep VmRSS /proc/$P/status 2>/dev/null | tr -cd 0-9; echo")


def _json(text):
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def _parse(output) -> tuple[str, dict | None, list | None, int | None]:
    """(보드 시각, 스냅샷, [fps, ch0..ch3 enable], 메모리 kB). 못 읽은 것은 None 이다."""
    fields = {line[0]: line[2:] for line in (output or "").splitlines() if line[1:2] == "="}
    snap, conf, rss = _json(fields.get("S")), _json(fields.get("E")), fields.get("R", "")
    if not isinstance(snap, dict) or not _is_number(snap.get("observed_monotonic_ms")):
        snap = None
    if not (isinstance(conf, list) and len(conf) == 1 + len(CHANNEL_ENABLE_KEYS)
            and _is_number(conf[0]) and conf[0] > 0 and all(isinstance(v, bool) for v in conf[1:])):
        conf = None
    return fields.get("N", "--"), snap, conf, int(rss) if rss.isdigit() else None


def _enabled(conf: list) -> list[str]:
    return [ch for (ch, _key), on in zip(CHANNEL_ENABLE_KEYS, conf[1:]) if on]


class _Watch:
    def __init__(self) -> None:
        self.began = time.monotonic()
        self.started: float | None = None
        self.read_at = self.began
        self.seen: tuple | None = None  # 마지막으로 읽은 스냅샷의 (boot_id, pid, observed_monotonic_ms)
        self.counts: dict = {}          # 채널 → (프레임 수, observed_monotonic_ms)
        self.data: dict = {"waiting": "", "waited_sec": 0, "passed_sec": 0, "finished": False, "last_at": None,
                           "max_gap_sec": 0, "conf": None, "lowest_fps": {}, "rss_kb": [], "problems": {},
                           "readings": []}

    def _problem(self, label: str, detail: str) -> None:
        self.data["problems"].setdefault(label, []).append(detail)

    def read(self, output, cfg: dict) -> None:
        now, data = time.monotonic(), self.data
        at, snap, conf, rss = _parse(output)
        before = self.seen
        if snap:
            self.seen = (snap.get("boot_id"), snap.get("pid"), snap["observed_monotonic_ms"])
        # 죽은 gstApp 이 남긴 파일을 가르려고 앞에서 읽은 것과 달라진 스냅샷만 쓴다
        updated = bool(snap and before and self.seen != before)
        if self.started is None:
            data["waited_sec"] = int(now - self.began)
            if data["waiting"] and data["waited_sec"] >= START_WAIT_SEC:
                return  # 그 안에 읽은 값으로 시작하지 못했다. 지금 프레임이 들어와 있어도 시작하지 않는다
            data["waiting"] = self._not_ready(snap if updated else None, conf, cfg)
            if data["waiting"]:
                return
            self.started = self.read_at = now
            data["conf"] = conf
        elif updated:
            self._compare(at, before, conf)
        data["passed_sec"] = int(now - self.started)
        if not updated:
            data["readings"].append(f"{at} no reading")
            return
        rates = self._measure(at, _channels(snap), cfg)
        if rss is not None:
            data["rss_kb"] = [*data["rss_kb"][:1], rss]
        data["readings"].append(", ".join([at, *rates, f"rss {rss or '-'}kB"]))
        data["max_gap_sec"] = max(data["max_gap_sec"], int(now - self.read_at))
        data["last_at"], self.read_at = at, now
        data["finished"] = now - self.started >= cfg["watch_hours"] * 3600

    def _not_ready(self, snap, conf, cfg: dict) -> str:
        """감시를 시작할 수 없는 이유. 시작할 수 있으면 빈 문자열."""
        if conf is None:
            return "edgeconf unreadable: fps or ch0..ch3 enable"
        if not _enabled(conf):
            return "no enabled channel"
        if snap is None:
            return f"{cfg['path']} not present or not updating"
        channels = _channels(snap)
        empty = [f"{ch} ({(channels.get(ch) or {}).get('code')})" for ch in _enabled(conf)
                 if not (channels.get(ch) or {}).get("counter")]
        return f"no frames from {', '.join(empty)}" if empty else ""

    def _compare(self, at: str, before: tuple, conf) -> None:
        """앞에서 읽은 것과 비교해 재부팅, gstApp 재시작, 설정 변경을 적는다."""
        if self.seen[0] != before[0]:
            self._problem("board rebooted", at)
        elif self.seen[1] != before[1]:
            self._problem("gstApp restarted", f"{at} (pid {before[1]}->{self.seen[1]})")
        if self.seen[:2] != before[:2]:
            self.counts.clear()
        if conf and conf != self.data["conf"]:
            self._problem("edgeconf fps or channels changed", f"{at} ({self.data['conf']}->{conf})")
            self.data["conf"] = conf

    def _measure(self, at: str, channels: dict, cfg: dict) -> list[str]:
        """켜진 채널마다 앞에서 읽은 뒤의 평균 fps 를 재고, 모자라면 적는다."""
        expected, now_ms, rates = self.data["conf"][0], self.seen[2], []
        limit = expected * (1 - cfg.get("fps_tolerance_pct", DEFAULT_FPS_TOLERANCE_PCT) / 100)
        for ch in _enabled(self.data["conf"]):
            channel = channels.get(ch) or {}
            count = channel.get("counter")
            if count is None:  # gstApp 이 채널을 껐거나 파이프라인 오류를 알린 것이다
                self._problem(f"{ch} no frame count", f"{at} {channel.get('code')}")
                rates.append(f"{ch} -")
                continue
            if ch in self.counts:
                count_before, ms_before = self.counts[ch]
                fps = (count - count_before) * 1000 / (now_ms - ms_before)
                rates.append(f"{ch} {fps:.1f}fps")
                lowest = self.data["lowest_fps"]
                lowest[ch] = min(round(fps, 1), lowest.get(ch, expected * 100))
                if fps < limit:
                    self._problem(f"{ch} below {limit:g}fps", f"{at} {fps:.1f}fps")
            self.counts[ch] = (count, now_ms)
        return rates


def collect(ssh, cfg: dict) -> dict:
    watch = _watches.setdefault(ssh, _Watch())
    if not watch.data["finished"]:  # 다 본 뒤에는 다른 점검 때문에 다시 불려도 판정을 바꾸지 않는다
        watch.read(ssh.run(watch_command(cfg["path"])), cfg)
    return watch.data


def _listed(items: list[str]) -> str:
    more = len(items) - _SHOWN
    return ", ".join(items[:_SHOWN]) + (f" and {more} more" if more > 0 else "")


def validate(data: dict, cfg: dict) -> tuple[bool, str]:
    if data["waiting"]:
        if data["waited_sec"] < START_WAIT_SEC:
            return (False, f"watch not started, {data['waiting']} — {WAIT_TOKEN}")
        return (False, f"watch not started in {START_WAIT_SEC}s, {data['waiting']}")

    hours = cfg["watch_hours"]
    problems = [f"{label} {len(found)}x: {_listed(found)}" for label, found in data["problems"].items()]
    if not data["finished"]:
        if data["passed_sec"] >= hours * 3600:
            return (False, "; ".join([f"{cfg['path']} not updated since {data['last_at']}", *problems]))
        progress = f"{data['readings'][-1]} (watched {data['passed_sec'] / 3600:.1f}h of {hours}h)"
        return (False, "; ".join([progress, *problems]) + f" — {WAIT_TOKEN}")

    lowest = ", ".join(f"{ch} {fps}fps" for ch, fps in data["lowest_fps"].items())
    rss = "->".join(f"{kb}kB" for kb in data["rss_kb"]) or "unreadable"
    summary = (f"watched {data['passed_sec'] / 3600:.1f}h, {len(data['readings'])} readings up to "
               f"{data['max_gap_sec']}s apart, lowest {lowest} (expected {data['conf'][0]}fps), gstApp RSS {rss}")
    return (False, "; ".join([*problems, summary])) if problems else (True, f"OK ({summary})")
