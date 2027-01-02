"""검증 단계 자동 retry 정책 (중앙 관리).

기본 검증 시간(stabilize_sec, monitor.duration_sec)은 그대로 두고,
첫 검증 결과가 안정화 미달(SSH 끊김, recovering, NEED_2_FINALIZES,
i2c 빈 응답 등)이면 일정 간격으로 snapshot을 다시 수집하여 재평가한다.

환경변수로 동작 조정 가능:
  PIM_VERIFY_MAX_ATTEMPTS  (default: 3)   — 첫 검증 포함 총 시도 횟수
  PIM_VERIFY_RETRY_WAIT    (default: 60)  — attempt 사이 대기 초

run_case (pim_check.py)와 _run_single_case (plan.py) 모두에서
동일 정책을 쓰도록 import 해서 사용한다.
"""
from __future__ import annotations

import os
import time
from typing import Callable

MAX_ATTEMPTS = int(os.environ.get("PIM_VERIFY_MAX_ATTEMPTS", "3"))
RETRY_WAIT_SEC = int(os.environ.get("PIM_VERIFY_RETRY_WAIT", "60"))

CPU_UNAVAILABLE = " CPU unavailable"
RECORDING_WINDOW = "NEED_RECORDING_WINDOW"
FRAME_WATCH = "NEED_FRAME_WATCH"

STABILIZATION_INDICATORS: tuple[str, ...] = (
    "NEED_2_FINALIZES",
    "recovering",
    "NO_SSH",
    "SETUP_EXCEPTION",
    "SshConnection",
    "SshTimeout",
    # 부팅/케이스 전환 직후 코어 프로세스가 아직 안 떴을 수 있다 — '준비 중'으로
    # 보고 재시도한다. 영속적으로 죽어 있으면 재시도 소진 후 최종 fail 로 남는다.
    # (process 체크 실패 형식: "<proc> is not running" — 앞 공백으로 'is_not_running'
    #  같은 프로세스명과의 오매칭 방지)
    " is not running",
    # CPU 를 읽지 못함(명령 실패, 조회 사이 프로세스 종료) — 이탈이 아니라 아직 재지 못한
    # 것이라 재시도한다. 계속 못 읽으면 재시도 소진 후 fail 로 남는다 (checks/process.py).
    CPU_UNAVAILABLE,
    # 부팅 경계 직후 파일이 아직 finalize 되지 않아 ffprobe 가 메타데이터를 읽지 못하는
    # 경우 — 녹화가 완성된 뒤 재시도하면 해소된다.
    "FAIL:NO_BR",   # bitrate 측정 불가 (파일 미완성)
    "FAIL:NO_DUR",  # duration 측정 불가 (파일 미완성)
    # 이번 부팅(세션 앵커 이후)의 완성 파일이 아직 없음 — 재부팅 감지가 빨라진 뒤(#173·#178)
    # 첫 수집이 첫 세그먼트 완성 전에 와서 multi 케이스가 3회 연속 NO_FILE → stable-fail
    # 조기 종료 → case 재시도로 이어졌다(2026-10-19 .4 comprehensive). 끝내 파일이 없으면
    # 창·재시도 소진 후 fail 로 남는다. (FAIL:NO_SESSION_ANCHOR 는 설정 문제라 해당 없음)
    "FAIL:NO_FILE",
    # 부팅 직후 gstApp 기동 ~ camera-health 첫 발행(1Hz) 사이 창 — cam_health 체크가
    # early_boot_grace_sec 안의 파일 부재를 이 토큰으로 분류한다 (checks/cam_health.py).
    "NEED_PRODUCER_SNAPSHOT",
    # frame_flow 체크의 과도 상태(스냅샷 부재·sequence 정지·enabled 채널 카운터 미증가)
    # — monitor 가 stable-fail 조기 종료 없이 계속 기다리게 한다. 창이 끝나도 지속되면
    # merge 결과가 fail 로 남는다 (checks/frame_flow.py).
    "NEED_FRAME_FLOW",
    # 부팅한 지 얼마 안 돼 연속 녹화를 판정할 구간이 아직 차지 않았다 (checks/recording_continuity.py).
    RECORDING_WINDOW,
    # 오래 지켜보는 시간이 아직 차지 않았다 (checks/frame_watch.py).
    FRAME_WATCH,
)


def is_stabilization_reason(reason) -> bool:
    """단일 reason 문자열이 '장애가 아니라 아직 준비 안 됨' 신호인지 판정.

    NEED_2_FINALIZES / recovering / NO_SSH 등(STABILIZATION_INDICATORS) 또는 i2c
    register 빈 응답이면 True. fail 과 pending 을 가르는 단일 출처.
    """
    r = str(reason or "")
    if any(s in r for s in STABILIZATION_INDICATORS):
        return True
    # i2c register 빈 응답 (recovering 상태 의심)
    if "failed (got: )" in r or "failed (got: '')" in r:
        return True
    return False


def is_stabilization_fail(results: list) -> bool:
    """안정화 미달(=재시도 가치 있음) 시그널이 결과에 있는지 판정."""
    reasons = [str(r.get("reason") or "") for r in results
               if isinstance(r, dict) and not r.get("passed") and "known_issue" not in r]
    waiting = [r for r in reasons if is_stabilization_reason(r)]
    if len(waiting) < len(reasons):
        # CPU 를 못 읽었거나(#208) 녹화 구간이나 지켜보는 시간이 차지 않았다는 이유만으로 다른 체크의
        # 실제 실패까지 retry 로 지우지 않는다
        waiting = [r for r in waiting if not any(s in r for s in (CPU_UNAVAILABLE, RECORDING_WINDOW, FRAME_WATCH))]
    return bool(waiting)


def _has_real_fail(results: list) -> bool:
    return any(
        isinstance(r, dict) and not r.get("passed") and "known_issue" not in r
        for r in results
    )


def _keep_post_pass_fails(new_results: list, prev_results: list) -> list:
    """retry snapshot 결과에 monitor 의 post-pass 실패 entry(#170)를 덮어쓴다.

    full monitor 에서 첫 전-체크 통과 뒤 관측된 비-안정화 실패는 retry snapshot 통과로
    지워지면 안 된다 — 그 이탈을 잡으려고 창 끝까지 관측하는 것이기 때문이다.
    """
    sticky = {r.get("name"): r for r in prev_results
              if isinstance(r, dict) and r.get("post_pass_fail")}
    if not sticky:
        return new_results
    out = [sticky.pop(r.get("name"), r) if isinstance(r, dict) else r for r in new_results]
    return out + list(sticky.values())


def run_verify_with_retry(
    engine,
    ssh,
    effective_duration: int = 0,
    log: Callable[[str], None] | None = None,
    until_pass: bool = False,
) -> tuple[list, int, int]:
    """첫 검증(snapshot 또는 monitor) → 안정화 의심이면 60s 대기 후 snapshot 재수집.

    Args:
        engine: Engine 인스턴스 (run_snapshot, run_monitor 보유)
        ssh: SshClient (check_connectivity 보유)
        effective_duration: monitor.duration_sec > 0 이면 monitor, 아니면 snapshot
        log: 진행 메시지 출력 콜백 (None이면 silent)
        until_pass: True 면 monitor 가 전 체크 통과 스냅샷에서 조기 종료(duration 은 상한).
                    finalize-aware sanity gate(smoke) 용 — 카메라 case 단축.

    Returns:
        (results, collected, total) — 마지막 채택된 검증 결과.

    재시도 정책:
      - attempt 1: 정상 snapshot 또는 monitor
      - attempt 2~MAX: 60s 대기 후 snapshot (monitor는 1회 더 돌리지 않음 — 시간 단축)
      - 안정화 indicator 없으면 첫 결과를 그대로 채택 (진짜 fail은 즉시 종료)
    """
    def _say(msg: str) -> None:
        if log:
            log(msg)

    # attempt 1
    if effective_duration <= 0:
        results = engine.run_snapshot()
        collected, total = 1, 1
    else:
        results, collected, total = engine.run_monitor(
            until_pass=until_pass, duration_sec=effective_duration)

    for attempt in range(2, MAX_ATTEMPTS + 1):
        if not _has_real_fail(results):
            break
        if not is_stabilization_fail(results):
            break  # 진짜 fail은 retry 가치 없음
        _say(f"  [verify retry {attempt}/{MAX_ATTEMPTS}] 안정화 의심 fail 감지, "
             f"{RETRY_WAIT_SEC}s 대기 후 snapshot 재수집...")
        time.sleep(RETRY_WAIT_SEC)
        if not ssh.check_connectivity():
            _say(f"  [verify retry {attempt}/{MAX_ATTEMPTS}] SSH 응답 없음, 다음 attempt 대기")
            continue
        try:
            new_results = engine.run_snapshot()
            # monitor 의 post-pass 실패(#170)는 retry snapshot 통과로 지우지 않는다.
            results = _keep_post_pass_fails(new_results, results)
            # snapshot 재실행은 단일 sample
            collected, total = 1, 1
        except Exception as e:
            _say(f"  [verify retry {attempt}/{MAX_ATTEMPTS}] snapshot 실패: {e}")
            continue

    return results, collected, total
