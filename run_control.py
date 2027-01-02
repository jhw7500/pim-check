"""run_control — 웹뷰어에서 plan 런을 시작/중지하기 위한 순수 로직.

뷰어(pim_web_viewer)는 이 모듈의 검증·상태파일 함수를 사용해 pim_check.py
서브프로세스를 안전하게 spawn/stop 한다. 여기에는 subprocess 실행이 없는
검증/상태 관리 로직만 둔다(테스트 용이 + 명령 주입 방지의 단일 지점).

보안:
  - plan 은 list_plans 화이트리스트에 있어야 한다(임의 --plan 차단).
  - host/user 는 엄격한 정규식으로 제한.
  - 실제 spawn 은 shell 없이 argv 리스트로 실행(뷰어 측). 여기서 값만 검증.
"""
from __future__ import annotations

import json
import os
import re
import socket

# 호스트: IPv4/호스트네임 문자만 (shell 미사용이지만 추가 방어).
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,253}$")
# 유저: 일반 유닉스 계정 문자.
_USER_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
_CONTROL_FILE = ".control.json"

# 예약 시스템(jhw-control)에 등록된 보드의 주소 → board id. 이 주소는 예약을 잡아야 시작한다.
RESERVED_BOARDS = {"192.168.214.4": "pim"}
# 보드를 바꾸지 않는 plan — 시작 확인 창을 띄우지 않는다. tests/test_plans_read_only.py 가
# 이 목록의 plan 이 정말 읽기만 하는지 검사한다.
READ_ONLY_PLANS = frozenset({"smoke_safe", "smoke_4ch_gate"})


def reserved_board(host: str) -> str | None:
    """host 가 예약 대상 보드면 board id. 192.168.214.004 처럼 달리 적은 같은 주소도 알아본다."""
    try:
        host = socket.inet_ntoa(socket.inet_aton(host))
    except OSError:
        pass
    return RESERVED_BOARDS.get(host)


def is_valid_host(host) -> bool:
    """multi-target API 가 query/body 의 host 입력을 검증할 때 공유하는 게이트.

    spawn 검증(``validate_start_request``)이 쓰는 ``_HOST_RE`` 와 동일한 규칙이라
    read endpoint(예: /api/events?host=) 와 write endpoint(/start)가 같은
    안전 경계를 갖는다. directory traversal 등 path 주입을 1차 차단한다.
    """
    return isinstance(host, str) and bool(_HOST_RE.match(host))


def validate_start_request(params: dict, available_plans: list[str]) -> tuple[bool, str | None, dict]:
    """start 요청 파라미터 검증. (ok, error, clean) 반환.

    clean 은 검증 통과 시 {plan, host, user, password} (양끝 공백 제거).
    password 는 형식 제한 없음(임의 비밀번호 허용) — 뷰어 spawn 시 argv 가 아니라
    env(PIM_PASSWORD)로 전달되어 ps/proc 노출과 주입을 모두 회피한다.
    """
    if not isinstance(params, dict):
        return False, "invalid request body", {}
    plan = str(params.get("plan", "")).strip()
    host = str(params.get("host", "")).strip()
    user = str(params.get("user", "")).strip()
    password = str(params.get("password", ""))
    if not plan:
        return False, "plan is required", {}
    if plan not in available_plans:
        return False, f"unknown plan: {plan}", {}
    if not _HOST_RE.match(host):
        return False, "invalid host", {}
    if not _USER_RE.match(user):
        return False, "invalid user", {}
    if password == "":
        return False, "password is required", {}
    return True, None, {"plan": plan, "host": host, "user": user, "password": password}


def control_state_path(events_dir: str) -> str:
    return os.path.join(events_dir, _CONTROL_FILE)


def write_control(events_dir: str, info: dict) -> None:
    """추적 정보({pid, plan, host, started_at}) 를 상태파일에 기록."""
    with open(control_state_path(events_dir), "w", encoding="utf-8") as f:
        json.dump(info, f)


def read_control(events_dir: str) -> dict | None:
    """상태파일을 읽어 dict 반환(없거나 깨졌으면 None)."""
    path = control_state_path(events_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def clear_control(events_dir: str) -> None:
    try:
        os.remove(control_state_path(events_dir))
    except OSError:
        pass


def pid_alive(pid: int) -> bool:
    """프로세스 생존 여부(POSIX, signal 0)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 존재하지만 권한 없음
    return True


def active_pid(events_dir: str) -> int | None:
    """현재 뷰어가 관리 중인 살아있는 런의 PID(없으면 None). 죽었으면 상태파일 정리."""
    info = read_control(events_dir)
    if not info:
        return None
    pid = info.get("pid")
    if isinstance(pid, int) and pid_alive(pid):
        return pid
    clear_control(events_dir)
    return None
