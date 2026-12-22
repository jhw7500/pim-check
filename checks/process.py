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


def _interval_command(pid: str) -> str:
    """누적 CPU 시간을 1초 간격으로 두 번 읽는다. 보드에서 기다려 SSH 지연이 섞이지 않는다."""
    sample = f"cat /proc/uptime /proc/{pid}/stat 2>/dev/null"
    return f"{sample}; sleep 1; {sample} || true"


def _interval_cpu(raw: str | None) -> float:
    """두 표본 사이의 CPU 사용률(%, 코어 하나 = 100). 잴 수 없으면 이유를 담은 ValueError."""
    lines = (raw or "").splitlines()
    if len(lines) != 4:
        raise ValueError(f"process exited or sample failed ({len(lines)} of 4 lines)")
    samples = []
    for uptime, stat in (lines[:2], lines[2:]):
        # 프로세스 이름에 공백·괄호가 있을 수 있어 마지막 ") " 뒤(3번째 필드, state)부터 센다
        fields = stat.rpartition(") ")[2].split()
        try:
            samples.append((float(uptime.split()[0]), int(fields[11]) + int(fields[12]), fields[19]))
        except (IndexError, ValueError):
            raise ValueError(f"unreadable sample {uptime[:40]!r} {stat[:80]!r}") from None
        if fields[0] in ("Z", "X"):
            raise ValueError(f"process exited (state {fields[0]})")
    (before, old_ticks, old_start), (after, new_ticks, new_start) = samples
    if old_start != new_start:
        raise ValueError("process restarted during the sample")
    if after - before < 0.5:
        raise ValueError(f"sample window was {after - before:.2f}s")
    # utime·stime 은 1/100초 단위(USER_HZ)라 tick/초 가 그대로 % 다
    return round((new_ticks - old_ticks) / (after - before), 1)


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
                pid = lines[0].strip()
                if proc == "gstApp":
                    # ps %cpu 는 시작 뒤 전체 평균이라, 지금 멈춰 있어도 한동안 높게 나온다
                    try:
                        cpu[proc] = _interval_cpu(ssh.run(_interval_command(pid)))
                    except ValueError as exc:
                        cpu[proc] = None
                        cpu_errors[proc] = str(exc)
                    continue
                # ps -C는 정확한 이름만 지원하므로 PID 기반으로 CPU 조회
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

        # 판정에 쓰는 CPU 를 읽지 못했으면 정상 여부를 알 수 없으므로 실패로 본다.
        # 이 사유는 재시도 대상이라(verify_retry) 다른 문제와 함께 적으면 실제 위반까지
        # 재시도로 지워진다 — 그때는 적지 않고 data["cpu_errors"] 에만 남긴다.
        if not issues:
            for proc in ("BG_Check_for_pim", "gstApp"):
                if proc in data.get("cpu_errors", {}):
                    issues.append(f"{proc} CPU unavailable: {data['cpu_errors'][proc]}")

        if issues:
            return (False, "; ".join(issues))
        return (True, "OK")
