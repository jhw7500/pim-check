"""gstApp CPU 표본(/proc/uptime + /proc/<pid>/stat 두 번)의 가짜 출력을 만든다."""
from __future__ import annotations


def stat_line(ticks: int, start: int = 500, comm: str = "gstApp", state: str = "S") -> str:
    """utime·stime 의 합이 ticks 인 /proc/<pid>/stat 한 줄."""
    fields = [state] + ["0"] * 49
    fields[11], fields[12] = str(ticks - ticks // 3), str(ticks // 3)
    fields[19] = str(start)
    return f"101 ({comm}) " + " ".join(fields)


def gst_sample(pct: float, window: float = 1.0) -> str:
    """window 초 동안 pct% 를 쓴 표본 (1 tick = 1/100초)."""
    return "\n".join([
        "100.00 390.00", stat_line(1000),
        f"{100 + window:.2f} 394.00", stat_line(1000 + round(pct * window)),
    ])
