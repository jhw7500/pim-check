"""
checks/thermal.py - CPU/SoC 온도 체크
"""
from __future__ import annotations

from checks.base_check import BaseCheck

THERMAL_ZONE_PATH = "/sys/devices/virtual/thermal/thermal_zone{}/temp"


class ThermalCheck(BaseCheck):
    name = "thermal"

    def collect(self, ssh, config: dict) -> dict:
        temps: dict[int, float] = {}
        unread: dict[int, str] = {}
        for zone in range(2):
            path = THERMAL_ZONE_PATH.format(zone)
            # 센서 값이 준비되지 않은 순간에는 읽기가 실패할 수 있어 1초 뒤 한 번 더 읽는다
            result = ssh.run(f"cat {path} 2>/dev/null || {{ sleep 1; cat {path}; }}")
            try:
                temps[zone] = int(result) / 1000.0
            except (TypeError, ValueError):
                unread[zone] = repr(result)
        max_temp = max(temps.values()) if temps else 0.0
        return {"temps": temps, "max_temp": max_temp, "unread": unread}

    def validate(self, data: dict, config: dict) -> tuple[bool, str]:
        thermal_cfg = config.get("thermal", {})
        max_allowed = thermal_cfg.get("max_temp_c", 85)
        warn_temp = thermal_cfg.get("warn_temp_c", 80)
        max_temp = data["max_temp"]

        if max_temp > max_allowed:
            return (False, f"Temperature {max_temp} > max {max_allowed}")
        # 못 읽은 구역이 있으면 뜨거운지 알 수 없으므로 실패로 본다
        unread = data.get("unread") or {}
        if unread:
            return (False, "; ".join(f"thermal_zone{zone} unreadable (got: {got})"
                                     for zone, got in sorted(unread.items())))
        if max_temp > warn_temp:
            return (True, f"WARN: Temperature {max_temp} > warn {warn_temp}")
        return (True, "OK")
