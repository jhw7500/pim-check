from __future__ import annotations

import math

from checks.base_check import BaseCheck


def _parse_cpu(raw: str | None) -> float | None:
    """ps 의 %cpu 출력을 읽는다. 숫자가 아니거나 있을 수 없는 값이면 None (0% 와 구분)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


class ProcessCheck(BaseCheck):
    name = "process"

    def collect(self, ssh, config: dict) -> dict:
        """타겟에서 프로세스 실행 여부 및 CPU 사용률을 수집한다."""
        proc_config = config.get("processes", {})
        required = proc_config.get("required", [])
        optional = proc_config.get("optional", [])
        all_procs = required + optional

        running = []
        missing = []
        cpu: dict[str, float | None] = {}
        cpu_errors: dict[str, str] = {}

        for proc in all_procs:
            # pgrep -x: 정확한 프로세스 이름 매칭 (바이너리)
            # pgrep -f: 명령줄 전체 매칭 (셸 스크립트 폴백)
            result = ssh.run(f"pgrep -x {proc}")
            if not result:
                result = ssh.run(f"pgrep -f {proc}")
            # 빈 문자열("")도 '미기동'으로 취급. pgrep 은 매치 없으면 exit!=0 + 빈 stdout 을
            # 내는데, ssh.run 이 "" 를 돌려주면 'result is not None' 으로는 안 걸러져
            # splitlines()[0] 가 IndexError 를 냈다(리부트 직후 프로세스 미기동 윈도우).
            # truthiness 로 None/"" 를 함께 처리한다.
            lines = result.splitlines() if result else []
            if lines:
                running.append(proc)
                # ps -C는 정확한 이름만 지원하므로 PID 기반으로 CPU 조회
                pid = lines[0].strip()
                cpu_raw = ssh.run(f"ps -p {pid} -o %cpu= 2>/dev/null | head -1")
                cpu[proc] = _parse_cpu(cpu_raw)
                if cpu[proc] is None:
                    cpu_errors[proc] = f"ps output {cpu_raw!r}"
            else:
                missing.append(proc)

        return {"running": running, "missing": missing, "cpu": cpu, "cpu_errors": cpu_errors}

    def validate(self, data: dict, config: dict) -> tuple[bool, str]:
        """수집된 데이터를 기준값과 비교하여 통과 여부를 반환한다."""
        required = config.get("processes", {}).get("required", [])
        cpu_config = config.get("cpu", {})
        bg_check_max = cpu_config.get("bg_check_max_pct", 3.0)
        gst_range = cpu_config.get("gst_range", [0, 100])
        gst_min = gst_range[0] if len(gst_range) >= 1 else 0
        gst_max = gst_range[1] if len(gst_range) >= 2 else 100

        issues = []

        # 필수 프로세스 누락 확인
        for proc in required:
            if proc in data["missing"]:
                issues.append(f"{proc} is not running")

        # 판정에 쓰는 CPU 를 읽지 못했으면 정상 여부를 알 수 없으므로 실패로 본다
        for proc in ("BG_Check_for_pim", "gstApp"):
            if proc in data.get("cpu_errors", {}):
                issues.append(f"{proc} CPU unavailable: {data['cpu_errors'][proc]}")

        # BG_Check_for_pim CPU 상한 확인
        bg_cpu = data["cpu"].get("BG_Check_for_pim")
        if bg_cpu is not None and bg_cpu > bg_check_max:
            issues.append(
                f"BG_Check_for_pim CPU {bg_cpu}% > max {bg_check_max}%"
            )

        # gstApp CPU 범위 확인
        gst_cpu = data["cpu"].get("gstApp")
        if gst_cpu is not None and not (gst_min <= gst_cpu <= gst_max):
            issues.append(
                f"gstApp CPU {gst_cpu}% out of range [{gst_min}, {gst_max}]"
            )

        if issues:
            return (False, "; ".join(issues))
        return (True, "OK")
